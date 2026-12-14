/* app.c — aplicação da equipe (Fase 3): câmera OV7725 + ISP + tela + cartão SD.
 *
 * Interface (tudo desenhado num framebuffer 160x128, firmware/gui):
 *   PREVIEW  imagem ao vivo (mini-ISP 160x120) + barra com o modo e as fotos no SD.
 *            K1 = tira a foto; girar = troca o modo do ISP; apertar = menu.
 *   FOTO     depois do K1: ISP completo 320x240 -> mostra -> salva no SD
 *            (CAPTURA -> ISP -> MOSTRA -> SALVA -> PREVIEW).
 *   MENU     Voltar / Galeria / Modo / Info / Formatar cartão. Girar = move,
 *            apertar = escolhe, K1 = sai.
 *   GALERIA  fotos do SD, da mais nova para a mais velha. Girar = navega,
 *            apertar = apagar (pede confirmação), K1 = sai.
 *
 * Modos do ISP (para comparar as etapas; a foto sai no modo escolhido):
 *   ISP completo | Crua (só demosaico, sem preto/WB/contraste/gama) | Sem WB |
 *   Sem contraste | Sem gama.
 *
 * Entradas: K1 (PC13) e os botões que o PC simula pela porta COM (K1, ESQ, DIR, OK:
 * ferramentas/interface.py, aba "Câmera"). Quando o encoder/potenciômetro de
 * verdade chegar, ele entra em le_evento() gerando os mesmos EV_ESQ/EV_DIR/EV_OK.
 *
 * Saídas da tela: a LCD física (0,96": recorte central; 1,8": inteira) e, se o PC
 * estiver mostrando a tela simulada (comando TELA), o framebuffer pelo USB.
 *
 * Comandos pela porta COM: FOTO (RAW cru), FOTOISP (foto processada para o PC),
 * LISTA (fotos do SD), SLOT n (manda a foto do slot n para o PC), PING, BOOT.
 * Sem câmera, as fotos usam um RAW sintético (barras de cor).
 */
#include "app.h"

#include <stdio.h>

#include "camera.h"
#include "cartao.h"
#include "fs.h"
#include "gui.h"
#include "isp.h"
#include "main.h"
#include "tela.h"
#include "usb_link.h"

/* Padrão do mosaico de Bayer que chega da câmera (depende do espelhamento/inversão
 * configurados em camera.c). AINDA NÃO CONFIRMADO: tire uma FOTO, abra na aba
 * "ISP no PC" e use "Testar os 4 padrões Bayer"; depois ajuste aqui. */
#define PADRAO_BAYER ISP_BGGR

#define LARGURA CAMERA_LARGURA /* 320 */
#define ALTURA CAMERA_ALTURA   /* 240 */
#define PREV_L (LARGURA / 2)   /* preview: 160x120 */
#define PREV_A (ALTURA / 2)
#define BARRA (GUI_A - PREV_A) /* barra de 8 linhas em cima da imagem */
#define TEMPO_FOTO_NA_TELA 2500u   /* ms que a foto fica parada na tela */
#define INTERVALO_ESPELHO_MS 100u  /* no máximo ~10 quadros/s para o PC */

#if PREV_L != GUI_L || BARRA < GUI_CHAR_A
#error "o preview precisa ter a largura da tela e sobrar espaço para a barra"
#endif

/* Buffers de imagem (seções definidas no STM32H743VITX_FLASH.ld):
 *   SRAM D2 (288 KB): RAW (escrito pelo DMA da câmera) 75 KB, saída RGB565 150 KB
 *                     e framebuffer da tela 40 KB;
 *   AXI SRAM (.bss): trabalho RGB16 de 450 KB. */
static uint8_t buf_raw[CAMERA_BYTES] __attribute__((section(".ram_d2"), aligned(32)));
static uint16_t buf_saida[LARGURA * ALTURA] __attribute__((section(".ram_d2"), aligned(32)));
static uint16_t buf_fb[GUI_L * GUI_A] __attribute__((section(".ram_d2"), aligned(32)));
static uint16_t buf_trabalho[LARGURA * ALTURA * 3] __attribute__((aligned(32)));

static img_t raw = {LARGURA, ALTURA, ISP_FMT_BAYER8, buf_raw};
static img_t trabalho = {LARGURA, ALTURA, ISP_FMT_RGB16, (uint8_t *)buf_trabalho};
static img_t saida = {LARGURA, ALTURA, ISP_FMT_RGB565, (uint8_t *)buf_saida};

/* ------------------------------------------------------------ estado */

typedef enum { MODO_ISP = 0, MODO_CRUA, MODO_SEM_WB, MODO_SEM_CONTRASTE, MODO_SEM_GAMA, N_MODOS } modo_t;
static const char *const NOME_MODO[N_MODOS] = {"ISP completo", "Crua", "Sem WB",
                                               "Sem contraste", "Sem gama"};

typedef enum { EV_NENHUM = 0, EV_K1, EV_ESQ, EV_DIR, EV_OK } evento_t;

typedef enum { T_PREVIEW, T_FOTO, T_MENU, T_GALERIA, T_CONFIRMA, T_INFO } tela_t;

typedef enum { ITEM_VOLTAR, ITEM_GALERIA, ITEM_MODO, ITEM_INFO, ITEM_FORMATAR, N_ITENS } item_t;

typedef enum { CONF_APAGAR, CONF_FORMATAR } confirma_t;

#define SD_AUSENTE (-100) /* sd_estado: cartão não respondeu */

typedef struct {
    float preto, ganhos[3], limites[2];
} info_isp_t;

static int camera_erro = CAMERA_SEM_RESPOSTA; /* resultado de camera_inicia() */
static camera_id_t camera_id;
static uint8_t lut_gama[256], lut_linear[256];
static uint32_t quadros_preview = 0;

/* Perfis ajustados pelo PC. São voláteis e voltam ao padrão ao reiniciar. */
typedef enum { TEMP_AUTO = 0, TEMP_FRIA, TEMP_NEUTRA, TEMP_QUENTE, N_TEMPS } temp_t;
typedef enum { CONT_BAIXO = 0, CONT_MEDIO, CONT_ALTO, N_CONTS } cont_t;
static const char *const NOME_TEMP[N_TEMPS] = {"automatica", "fria", "neutra", "quente"};
static const char *const NOME_CONT[N_CONTS] = {"baixo", "medio", "alto"};
static const float GANHO_TEMP[N_TEMPS][3] = {
    {1.00f, 1.00f, 1.00f}, /* AUTO calcula os ganhos; esta linha não é aplicada */
    {0.85f, 1.00f, 1.15f}, /* fria: mais azul */
    {1.00f, 1.00f, 1.00f}, /* neutra */
    {1.15f, 1.00f, 0.85f}, /* quente: mais vermelho */
};
static const float P_CONT[N_CONTS][2] = {
    {0.1f, 99.9f}, /* baixo: corta quase nada */
    {1.0f, 99.0f}, /* médio: padrão anterior */
    {5.0f, 95.0f}, /* alto: esticamento mais forte */
};
static temp_t perfil_temp = TEMP_AUTO;
static cont_t perfil_cont = CONT_MEDIO;
static int gama_x10 = 16;

static tela_t tela = T_PREVIEW;
static modo_t modo = MODO_ISP;
static int menu_sel = 0;
static int galeria_slot = -1;
static int ultimo_slot = -1; /* última foto salva */
static confirma_t confirma;
static uint32_t foto_ate = 0;
static int redesenhar = 1; /* telas paradas (menu, galeria...) só redesenham quando muda algo */
static int espelho_pendente = 1;
static int sd_estado = SD_AUSENTE; /* SD_AUSENTE ou o retorno de fs_monta() */
static unsigned long ms_isp = 0, ms_sd = 0; /* tempos da última foto */

/* ------------------------------------------------------------ medição de tempo */

/* Contador de ciclos do núcleo (DWT): resolução de 2,5 ns a 400 MHz. */
static void contador_inicia(void)
{
    CoreDebug->DEMCR |= CoreDebug_DEMCR_TRCENA_Msk;
    DWT->LAR = 0xC5ACCE55u; /* destrava o DWT no Cortex-M7 */
    DWT->CYCCNT = 0;
    DWT->CTRL |= DWT_CTRL_CYCCNTENA_Msk;
}

static unsigned long us_desde(uint32_t c0)
{
    return (unsigned long)((DWT->CYCCNT - c0) / (SystemCoreClock / 1000000u));
}

/* ------------------------------------------------------------ tela */

/* Manda o framebuffer para a LCD e marca que o PC precisa recebê-lo. */
static void espelha(int forcar);

static void fb_pronto(int forcar)
{
    /* LCD física: inteira na 1,8"; na 0,96" (80 linhas), o recorte central. */
    tela_desenha(0, 0, TELA_LARGURA, TELA_ALTURA, buf_fb + ((GUI_A - TELA_ALTURA) / 2) * GUI_L,
                 GUI_L);
    espelho_pendente = 1;
    espelha(forcar);
}

/* Envia o framebuffer ao PC se ele estiver mostrando a tela simulada: quando mudou
 * (no máximo a cada INTERVALO_ESPELHO_MS, ou já se forcar) e, parado, 1 vez por
 * segundo (caso o PC tenha acabado de abrir a tela). */
static void espelha(int forcar)
{
    static uint32_t ultimo = 0;
    static int ativa_antes = 0;
    uint32_t agora = HAL_GetTick();
    int ativa = usb_link_tela_ativa();

    if (ativa && !ativa_antes) {
        espelho_pendente = 1;
    }
    ativa_antes = ativa;
    if (!ativa) {
        return;
    }
    if ((espelho_pendente && (forcar || agora - ultimo >= INTERVALO_ESPELHO_MS)) ||
        agora - ultimo >= 1000u) {
        ultimo = agora;
        espelho_pendente = 0;
        usb_link_envia_tela(buf_fb, GUI_L, GUI_A);
    }
}

static void texto_sd(char *s, int n)
{
    if (sd_estado == FS_OK) {
        snprintf(s, (size_t)n, "SD:%lu", (unsigned long)fs_ocupados());
    } else if (sd_estado == FS_SEM_FORMATO) {
        snprintf(s, (size_t)n, "SD:formatar");
    } else {
        snprintf(s, (size_t)n, "SD:--");
    }
}

/* Barra de cima: texto à esquerda e à direita. */
static void barra(const char *esq, uint16_t cor, const char *dir)
{
    gui_retangulo(0, 0, GUI_L, BARRA, GUI_PRETO);
    gui_texto(1, 0, esq, cor, GUI_SEM_FUNDO, 1);
    if (dir != 0) {
        gui_texto(GUI_L - gui_largura_texto(dir, 1), 0, dir, GUI_BRANCO, GUI_SEM_FUNDO, 1);
    }
}

static void barra_preview(void)
{
    char sd[16];
    texto_sd(sd, sizeof sd);
    barra(NOME_MODO[modo], modo == MODO_ISP ? GUI_BRANCO : GUI_AMARELO, sd);
}

/* Imagem RGB565 da saída (320x240) reduzida para a área abaixo da barra. */
static void desenha_saida_reduzida(void)
{
    gui_imagem(0, BARRA, buf_saida, LARGURA, ALTURA, LARGURA, 2);
}

/* Tela de mensagem: título + até duas linhas. */
static void tela_mensagem(const char *titulo, uint16_t cor, const char *l1, const char *l2)
{
    gui_limpa(GUI_CINZA_ESCURO);
    barra(titulo, cor, 0);
    if (l1 != 0) {
        gui_texto_centro(52, l1, GUI_BRANCO, GUI_SEM_FUNDO, 1);
    }
    if (l2 != 0) {
        gui_texto_centro(66, l2, GUI_CINZA, GUI_SEM_FUNDO, 1);
    }
}

/* ------------------------------------------------------------ RAW sintético */

/* Barras de cor (branco, amarelo, ciano, verde, magenta, vermelho, azul, preto) +
 * rampa de cinza, num mosaico BGGR com dominante esverdeada e preto em 12. Usado
 * quando a câmera não responde, para o resto do sistema continuar testável. */
static void gera_raw_sintetico(void)
{
    static const uint8_t BARRAS[8][3] = {
        {235, 235, 235}, {235, 235, 16}, {16, 235, 235}, {16, 235, 16},
        {235, 16, 235},  {235, 16, 16},  {16, 16, 235},  {16, 16, 16},
    };
    static const float GANHO_SENSOR[3] = {0.55f, 1.0f, 0.75f};
    uint32_t x, y;

    for (y = 0; y < ALTURA; y++) {
        for (x = 0; x < LARGURA; x++) {
            uint32_t cor[3];
            int canal;
            float lin;
            if (y < ALTURA * 2u / 3u) {
                const uint8_t *b = BARRAS[x * 8u / LARGURA];
                cor[0] = b[0];
                cor[1] = b[1];
                cor[2] = b[2];
            } else {
                cor[0] = cor[1] = cor[2] = x * 255u / (LARGURA - 1u);
            }
            canal = (y & 1u) == 0u ? ((x & 1u) == 0u ? 2 : 1) : ((x & 1u) == 0u ? 1 : 0);
            lin = (float)cor[canal] / 255.0f;
            lin = lin * lin * GANHO_SENSOR[canal];
            buf_raw[y * LARGURA + x] = (uint8_t)(12.0f + lin * 230.0f + 0.5f);
        }
    }
}

/* Enche buf_raw com um quadro: da câmera, ou sintético se não houver câmera. */
static int obtem_raw(const char *comando)
{
    uint32_t recebidos = 0;
    int r;

    if (camera_erro != CAMERA_OK) {
        gera_raw_sintetico();
        printf("%s: sem camera (%s), usando RAW sintetico\r\n", comando,
               camera_erro_texto(camera_erro));
        return 1;
    }
    r = camera_captura(buf_raw, &recebidos, 300);
    if (r != CAMERA_OK || recebidos != CAMERA_BYTES) {
        printf("%s: captura falhou: %s (chegaram %lu de %u bytes)\r\n", comando,
               camera_erro_texto(r), (unsigned long)recebidos, (unsigned)CAMERA_BYTES);
        return 0;
    }
    return 1;
}

/* ------------------------------------------------------------ ISP conforme o modo */

/* Nível de preto (0 no modo Crua) e a LUT que o demosaico usa. */
static float prepara_preto(uint16_t lut_preto[256])
{
    float nivel = modo == MODO_CRUA ? 0.0f : isp_estima_preto(&raw, 0.1f);
    isp_black_level_lut(nivel, lut_preto);
    return nivel;
}

/* Etapas depois do demosaico (rgb: RGB16, alterado no lugar) conforme o modo.
 * Ordem: gama -> WB -> contraste. t mantém [WB, contraste, gama] para os relatórios. */
static void pos_demosaico(img_t *rgb, img_t *rgb565, info_isp_t *info, unsigned long t[3])
{
    uint32_t c0;
    unsigned long dummy[3];
    if (t == 0) {
        t = dummy;
    }
    info->ganhos[0] = info->ganhos[1] = info->ganhos[2] = 1.0f;
    info->limites[0] = 0.0f;
    info->limites[1] = 1.0f;

    c0 = DWT->CYCCNT;
    isp_aplica_gama(rgb, rgb,
                    (modo == MODO_CRUA || modo == MODO_SEM_GAMA) ? lut_linear : lut_gama);
    t[2] = us_desde(c0);

    c0 = DWT->CYCCNT;
    if (modo != MODO_CRUA && modo != MODO_SEM_WB) {
        if (perfil_temp == TEMP_AUTO) {
            isp_wb_gray_world(rgb, rgb, info->ganhos);
        } else {
            info->ganhos[0] = GANHO_TEMP[perfil_temp][0];
            info->ganhos[1] = GANHO_TEMP[perfil_temp][1];
            info->ganhos[2] = GANHO_TEMP[perfil_temp][2];
            isp_wb_ganhos(rgb, rgb, info->ganhos);
        }
    }
    t[0] = us_desde(c0);

    c0 = DWT->CYCCNT;
    if (modo != MODO_CRUA && modo != MODO_SEM_CONTRASTE) {
        isp_contraste_esticamento(rgb, rgb, P_CONT[perfil_cont][0],
                                  P_CONT[perfil_cont][1], info->limites);
    }
    t[1] = us_desde(c0);

    /* A gama já foi aplicada em RGB16; aqui apenas converte para a saída RGB565. */
    isp_aplica_gama(rgb, rgb565, lut_linear);
}

/* ------------------------------------------------------------ preview */

/* Demosaico "superpixel": cada bloco 2x2 do mosaico vira 1 pixel RGB (R e B direto,
 * G = média dos dois verdes). Metade da resolução, quase de graça: ideal para o preview. */
static void superpixel(const uint16_t lut_preto[256])
{
    static const uint8_t COR[4][4] = {
        {0, 1, 1, 2}, /* RGGB */
        {2, 1, 1, 0}, /* BGGR */
        {1, 0, 2, 1}, /* GRBG */
        {1, 2, 0, 1}, /* GBRG */
    };
    const uint8_t *cor = COR[PADRAO_BAYER];
    uint32_t x, y;
    int k;

    for (y = 0; y < PREV_A; y++) {
        for (x = 0; x < PREV_L; x++) {
            const uint8_t *p = buf_raw + 2u * y * LARGURA + 2u * x;
            const uint8_t amostra[4] = {p[0], p[1], p[LARGURA], p[LARGURA + 1u]};
            uint32_t rgb[3] = {0, 0, 0};
            uint16_t *dst = buf_trabalho + 3u * (y * PREV_L + x);
            for (k = 0; k < 4; k++) {
                rgb[cor[k]] += lut_preto[amostra[k]];
            }
            dst[0] = (uint16_t)rgb[0];
            dst[1] = (uint16_t)(rgb[1] / 2u);
            dst[2] = (uint16_t)rgb[2];
        }
    }
}

/* Um quadro de preview: captura, mini-ISP em 160x120 direto no framebuffer. */
static void preview_quadro(void)
{
    static uint32_t ultimo_aviso = 0;
    uint16_t lut_preto[256];
    info_isp_t info;
    uint32_t recebidos = 0;
    img_t prev = {PREV_L, PREV_A, ISP_FMT_RGB16, (uint8_t *)buf_trabalho};
    img_t prev565 = {PREV_L, PREV_A, ISP_FMT_RGB565, (uint8_t *)(buf_fb + BARRA * GUI_L)};
    int r = camera_captura(buf_raw, &recebidos, 200);

    if (r != CAMERA_OK || recebidos != CAMERA_BYTES) {
        if (HAL_GetTick() - ultimo_aviso > 2000u) { /* não inunda o console */
            ultimo_aviso = HAL_GetTick();
            printf("preview: captura falhou: %s (chegaram %lu de %u bytes)\r\n",
                   camera_erro_texto(r), (unsigned long)recebidos, (unsigned)CAMERA_BYTES);
        }
        return;
    }
    prepara_preto(lut_preto);
    superpixel(lut_preto);
    pos_demosaico(&prev, &prev565, &info, 0);
    barra_preview();
    fb_pronto(0);
    quadros_preview++;
}

/* ------------------------------------------------------------ cartão SD */

static void monta_cartao(void)
{
    if (cartao_inicia() != 0) {
        sd_estado = SD_AUSENTE;
        printf("SD: sem cartao (ou nao respondeu)\r\n");
        return;
    }
    sd_estado = fs_monta(cartao_disco());
    printf("SD: cartao de %lu MB | %s", (unsigned long)(cartao_blocos() / 2048u),
           sd_estado == FS_OK ? "" : fs_erro_texto(sd_estado));
    if (sd_estado == FS_OK) {
        printf("%lu fotos em %lu slots", (unsigned long)fs_ocupados(),
               (unsigned long)fs_n_slots());
    }
    printf("\r\n");
}

/* Salva buf_saida no cartão. Devolve o slot ou um erro (negativo). */
static int salva_no_cartao(const info_isp_t *info)
{
    fs_cabecalho_t cab;
    uint32_t c0;
    int r, k;

    if (sd_estado != FS_OK) {
        monta_cartao(); /* cartão inserido depois de ligar? */
        if (sd_estado != FS_OK) {
            return sd_estado == SD_AUSENTE ? FS_ERRO_DISCO : sd_estado;
        }
    }
    cab.w = LARGURA;
    cab.h = ALTURA;
    cab.fmt = ISP_FMT_RGB565;
    cab.modo = (uint8_t)modo;
    cab.n_bytes = isp_tamanho(LARGURA, ALTURA, ISP_FMT_RGB565);
    cab.tempo_ms = HAL_GetTick();
    for (k = 0; k < 3; k++) {
        cab.ganhos_wb_x1000[k] = (int32_t)(info->ganhos[k] * 1000.0f);
    }
    cab.preto_x1000 = (int32_t)(info->preto * 1000.0f);
    cab.contraste_x1000[0] = (int32_t)(info->limites[0] * 1000.0f);
    cab.contraste_x1000[1] = (int32_t)(info->limites[1] * 1000.0f);

    c0 = DWT->CYCCNT;
    r = fs_salva((const uint8_t *)buf_saida, &cab);
    ms_sd = us_desde(c0) / 1000ul;
    if (r >= 0) {
        printf("SD: foto %lu salva no slot %d (%lu ms)\r\n", (unsigned long)cab.seq, r, ms_sd);
        ultimo_slot = r;
    } else {
        printf("SD: erro ao salvar: %s\r\n", fs_erro_texto(r));
        if (r == FS_ERRO_DISCO) {
            sd_estado = SD_AUSENTE; /* cartão tirado? na próxima tenta iniciar de novo */
        }
    }
    return r;
}

/* ------------------------------------------------------------ fotos */

/* Envia a imagem e confirma pelo console (ajuda a saber de que lado foi um problema). */
static void envia_e_relata(const char *comando, const img_t *img)
{
    uint32_t c0 = DWT->CYCCNT;
    if (usb_link_envia_imagem(img)) {
        printf("%s: imagem enviada (%lu bytes em %lu ms)\r\n", comando,
               (unsigned long)isp_tamanho(img->w, img->h, (isp_fmt_t)img->fmt),
               us_desde(c0) / 1000ul);
    } else {
        printf("%s: imagem nao enviada (PC nao conectado ou parou de ler)\r\n", comando);
    }
}

static void foto_raw(void)
{
    if (!obtem_raw("FOTO")) {
        return;
    }
    printf("FOTO: RAW %ux%u (padrao configurado: %s)\r\n", LARGURA, ALTURA,
           PADRAO_BAYER == ISP_RGGB ? "RGGB" : PADRAO_BAYER == ISP_BGGR ? "BGGR"
           : PADRAO_BAYER == ISP_GRBG ? "GRBG" : "GBRG");
    envia_e_relata("FOTO", &raw);
}

/* CAPTURA -> ISP (completo, 320x240, no modo escolhido) -> MOSTRA -> SALVA e/ou envia. */
static void tira_foto(const char *comando, int salvar, int enviar)
{
    uint16_t lut_preto[256];
    info_isp_t info;
    unsigned long t[5];
    uint32_t c0;
    char txt[32];
    int r;

    tela_mensagem("Foto", GUI_AMARELO, "Capturando...", 0);
    fb_pronto(1);
    if (!obtem_raw(comando)) {
        tela_mensagem("Foto", GUI_VERMELHO, "Falha na captura", "veja o console");
        fb_pronto(1);
        tela = T_FOTO;
        foto_ate = HAL_GetTick() + TEMPO_FOTO_NA_TELA;
        return;
    }
    c0 = DWT->CYCCNT;
    info.preto = prepara_preto(lut_preto);
    t[0] = us_desde(c0);

    c0 = DWT->CYCCNT;
    isp_demosaico_bilinear(&raw, &trabalho, PADRAO_BAYER, lut_preto);
    t[1] = us_desde(c0);

    pos_demosaico(&trabalho, &saida, &info, &t[2]);
    ms_isp = (t[0] + t[1] + t[2] + t[3] + t[4]) / 1000ul;

    printf("ISP na placa (us), modo %s: preto %lu | demosaico %lu | gama %lu | WB %lu | "
           "contraste %lu | total %lu\r\n",
           NOME_MODO[modo], t[0], t[1], t[4], t[2], t[3], t[0] + t[1] + t[2] + t[3] + t[4]);
    /* newlib-nano não imprime float: valores x1000 em inteiro */
    printf("  preto=%d  ganhos WB x1000 = %d %d %d  contraste x1000 = %d a %d\r\n",
           (int)info.preto, (int)(info.ganhos[0] * 1000.0f), (int)(info.ganhos[1] * 1000.0f),
           (int)(info.ganhos[2] * 1000.0f), (int)(info.limites[0] * 1000.0f),
           (int)(info.limites[1] * 1000.0f));

    desenha_saida_reduzida();
    if (salvar) {
        barra("Salvando...", GUI_AMARELO, 0);
        fb_pronto(1);
        r = salva_no_cartao(&info);
        if (r >= 0) {
            snprintf(txt, sizeof txt, "Salva: foto %lu", (unsigned long)fs_seq(r));
            barra(txt, GUI_VERDE, 0);
        } else {
            barra(sd_estado == FS_SEM_FORMATO ? "SD sem formato: menu" : "Erro no SD",
                  GUI_VERMELHO, 0);
        }
    } else {
        barra("Foto para o PC", GUI_AMARELO, 0);
    }
    fb_pronto(1);
    if (enviar) {
        envia_e_relata(comando, &saida);
    }
    tela = T_FOTO;
    foto_ate = HAL_GetTick() + TEMPO_FOTO_NA_TELA;
}

/* LISTA: as fotos do cartão, da mais velha para a mais nova. */
static void lista_fotos(void)
{
    fs_cabecalho_t cab;
    int s;
    if (sd_estado != FS_OK) {
        monta_cartao();
    }
    if (sd_estado != FS_OK) {
        printf("LISTA: %s\r\n", sd_estado == SD_AUSENTE ? "sem cartao" : fs_erro_texto(sd_estado));
        return;
    }
    printf("LISTA: %lu fotos em %lu slots\r\n", (unsigned long)fs_ocupados(),
           (unsigned long)fs_n_slots());
    for (s = fs_vizinho(-1, +1); s >= 0; s = fs_vizinho(s, +1)) {
        int r = fs_le_cabecalho(s, &cab);
        if (r != FS_OK) {
            printf("  slot %d: %s\r\n", s, fs_erro_texto(r));
            continue;
        }
        printf("  slot %d: foto %lu, %ux%u, modo %s, t=%lu s\r\n", s, (unsigned long)cab.seq,
               cab.w, cab.h, cab.modo < N_MODOS ? NOME_MODO[cab.modo] : "?",
               (unsigned long)(cab.tempo_ms / 1000u));
    }
}

/* SLOT n: lê a foto do cartão e manda para o PC. n < 0: a da galeria, ou a última. */
static void envia_slot(int n)
{
    fs_cabecalho_t cab;
    img_t img;
    int r;
    if (n < 0) {
        n = tela == T_GALERIA && galeria_slot >= 0 ? galeria_slot
            : ultimo_slot >= 0 ? ultimo_slot : fs_vizinho(-1, -1);
    }
    if (sd_estado != FS_OK) {
        monta_cartao();
    }
    r = fs_carrega(n, (uint8_t *)buf_saida, sizeof buf_saida, &cab);
    if (r != FS_OK) {
        printf("SLOT %d: %s\r\n", n, fs_erro_texto(r));
        return;
    }
    printf("SLOT %d: foto %lu, modo %s\r\n", n, (unsigned long)cab.seq,
           cab.modo < N_MODOS ? NOME_MODO[cab.modo] : "?");
    img.w = cab.w;
    img.h = cab.h;
    img.fmt = cab.fmt;
    img.data = (uint8_t *)buf_saida;
    envia_e_relata("SLOT", &img);
}

/* ------------------------------------------------------------ telas paradas */

static const char *texto_item(int i)
{
    static char modo_txt[24];
    switch (i) {
    case ITEM_VOLTAR: return "Voltar";
    case ITEM_GALERIA: return "Galeria";
    case ITEM_MODO:
        snprintf(modo_txt, sizeof modo_txt, "Modo: %s", NOME_MODO[modo]);
        return modo_txt;
    case ITEM_INFO: return "Info";
    default: return "Formatar cartao";
    }
}

static void desenha_menu(void)
{
    int i;
    char sd[16];
    gui_limpa(GUI_CINZA_ESCURO);
    texto_sd(sd, sizeof sd);
    barra("MENU", GUI_AZUL, sd);
    for (i = 0; i < N_ITENS; i++) {
        int y = 14 + i * 16;
        if (i == menu_sel) {
            gui_retangulo(4, y - 3, GUI_L - 8, 14, GUI_AZUL);
        }
        gui_texto(10, y, texto_item(i), GUI_BRANCO, GUI_SEM_FUNDO, 1);
    }
    gui_texto_centro(GUI_A - 9, "gire: mover  OK: escolher", GUI_CINZA, GUI_SEM_FUNDO, 1);
}

static void desenha_galeria(void)
{
    fs_cabecalho_t cab;
    char esq[24], dir[16];
    int r, s, pos = 0;

    if (sd_estado != FS_OK) {
        tela_mensagem("GALERIA", GUI_AZUL,
                      sd_estado == SD_AUSENTE ? "Sem cartao SD" : fs_erro_texto(sd_estado),
                      "K1: voltar");
        return;
    }
    if (galeria_slot < 0 || fs_seq(galeria_slot) == 0u) {
        galeria_slot = fs_vizinho(-1, -1); /* a mais nova */
    }
    if (galeria_slot < 0) {
        tela_mensagem("GALERIA", GUI_AZUL, "Nenhuma foto", "K1: voltar");
        return;
    }
    for (s = galeria_slot; s >= 0; s = fs_vizinho(s, -1)) {
        pos++; /* posição em ordem cronológica */
    }
    r = fs_carrega(galeria_slot, (uint8_t *)buf_saida, sizeof buf_saida, &cab);
    gui_limpa(GUI_PRETO);
    if (r != FS_OK) {
        gui_texto_centro(60, fs_erro_texto(r), GUI_VERMELHO, GUI_SEM_FUNDO, 1);
    } else if (cab.w == LARGURA && cab.h == ALTURA && cab.fmt == ISP_FMT_RGB565) {
        desenha_saida_reduzida();
        if (cab.modo != MODO_ISP && cab.modo < N_MODOS) { /* lembra o modo da foto */
            gui_texto(2, GUI_A - 9, NOME_MODO[cab.modo], GUI_AMARELO, GUI_PRETO, 1);
        }
    } else {
        gui_texto_centro(60, "formato nao suportado", GUI_VERMELHO, GUI_SEM_FUNDO, 1);
    }
    snprintf(esq, sizeof esq, "%d/%lu  foto %lu", pos, (unsigned long)fs_ocupados(),
             (unsigned long)fs_seq(galeria_slot));
    snprintf(dir, sizeof dir, "OK:apagar");
    barra(esq, GUI_BRANCO, dir);
}

static void desenha_confirma(void)
{
    gui_limpa(GUI_CINZA_ESCURO);
    if (confirma == CONF_APAGAR) {
        barra("APAGAR", GUI_VERMELHO, 0);
        gui_texto_centro(40, "Apagar esta foto?", GUI_BRANCO, GUI_SEM_FUNDO, 1);
    } else {
        barra("FORMATAR", GUI_VERMELHO, 0);
        gui_texto_centro(34, "Formatar o cartao?", GUI_BRANCO, GUI_SEM_FUNDO, 1);
        gui_texto_centro(50, "Apaga TUDO, inclusive", GUI_AMARELO, GUI_SEM_FUNDO, 1);
        gui_texto_centro(60, "arquivos do PC (FAT)", GUI_AMARELO, GUI_SEM_FUNDO, 1);
    }
    gui_texto_centro(86, "OK: sim    K1: nao", GUI_BRANCO, GUI_SEM_FUNDO, 1);
}

static void desenha_info(void)
{
    char l[40];
    int y = 12;
    gui_limpa(GUI_CINZA_ESCURO);
    barra("INFO", GUI_AZUL, 0);
#define LINHA(...)                                                     \
    do {                                                               \
        snprintf(l, sizeof l, __VA_ARGS__);                            \
        gui_texto(4, y, l, GUI_BRANCO, GUI_SEM_FUNDO, 1);              \
        y += 11;                                                       \
    } while (0)
    if (camera_erro == CAMERA_OK) {
        LINHA("Camera: OV7725 (PID %04X)", camera_id.pid);
    } else {
        LINHA("Camera: %s", camera_erro_texto(camera_erro));
    }
    LINHA("Resolucao: %dx%d RAW", LARGURA, ALTURA);
    if (sd_estado == SD_AUSENTE) {
        LINHA("Cartao: ausente");
    } else {
        LINHA("Cartao: %lu MB", (unsigned long)(cartao_blocos() / 2048u));
        if (sd_estado == FS_OK) {
            LINHA("Fotos: %lu de %lu slots", (unsigned long)fs_ocupados(),
                  (unsigned long)fs_n_slots());
        } else {
            LINHA("Sem formato: use o menu");
        }
    }
    LINHA("Modo: %s", NOME_MODO[modo]);
    if (ms_isp > 0u) {
        LINHA("Ultima foto: ISP %lu ms", ms_isp);
        LINHA("             SD  %lu ms", ms_sd);
    }
#undef LINHA
    gui_texto_centro(GUI_A - 9, "K1/OK: voltar", GUI_CINZA, GUI_SEM_FUNDO, 1);
}

static void desenha_sem_camera(void)
{
    char sd[16];
    gui_limpa(GUI_CINZA_ESCURO);
    texto_sd(sd, sizeof sd);
    barra(NOME_MODO[modo], modo == MODO_ISP ? GUI_BRANCO : GUI_AMARELO, sd);
    gui_texto_centro(44, "SEM CAMERA", GUI_VERMELHO, GUI_SEM_FUNDO, 2);
    gui_texto_centro(70, camera_erro_texto(camera_erro), GUI_BRANCO, GUI_SEM_FUNDO, 1);
    gui_texto_centro(84, "K1 tira foto sintetica", GUI_CINZA, GUI_SEM_FUNDO, 1);
}

/* ------------------------------------------------------------ eventos */

/* Próximo evento: K1 físico (lido a cada 20 ms, filtra o repique) ou botão do PC.
 * Aqui entra o encoder/potenciômetro com botão quando chegar. */
static evento_t le_evento(void)
{
    static uint32_t t_k1 = 0;
    static int k1_antes = 0;
    uint32_t agora = HAL_GetTick();

    if (agora - t_k1 >= 20u) {
        int k1 = HAL_GPIO_ReadPin(K1_GPIO_Port, K1_Pin) == GPIO_PIN_SET;
        int apertou = k1 && !k1_antes;
        t_k1 = agora;
        k1_antes = k1;
        if (apertou) {
            return EV_K1;
        }
    }
    switch (usb_link_tecla()) {
    case USB_TECLA_K1: return EV_K1;
    case USB_TECLA_ESQ: return EV_ESQ;
    case USB_TECLA_DIR: return EV_DIR;
    case USB_TECLA_OK: return EV_OK;
    default: return EV_NENHUM;
    }
}

static void vai_para(tela_t nova)
{
    tela = nova;
    redesenhar = 1;
}

static void troca_modo(int passo)
{
    modo = (modo_t)(((int)modo + passo + N_MODOS) % N_MODOS);
    printf("modo do ISP: %s\r\n", NOME_MODO[modo]);
}

static void executa_confirma(void)
{
    int r;
    if (confirma == CONF_APAGAR) {
        int prox = fs_vizinho(galeria_slot, -1);
        if (prox < 0) {
            prox = fs_vizinho(galeria_slot, +1);
        }
        r = fs_apaga(galeria_slot);
        printf("SD: apagar slot %d: %s\r\n", galeria_slot, fs_erro_texto(r));
        galeria_slot = prox;
        vai_para(T_GALERIA);
        return;
    }
    tela_mensagem("FORMATAR", GUI_VERMELHO, "Formatando...", 0);
    fb_pronto(1);
    if (!cartao_ok()) {
        cartao_inicia();
    }
    r = cartao_ok() ? fs_formata(cartao_disco(), LARGURA, ALTURA, ISP_FMT_RGB565, 2u, 0u)
                    : FS_ERRO_DISCO;
    printf("SD: formatar: %s", fs_erro_texto(r));
    if (r == FS_OK) {
        printf(" (%lu slots)", (unsigned long)fs_n_slots());
    }
    printf("\r\n");
    sd_estado = r == FS_OK ? FS_OK : (cartao_ok() ? r : SD_AUSENTE);
    galeria_slot = ultimo_slot = -1;
    vai_para(T_MENU);
}

static void trata_evento(evento_t ev)
{
    int passo = ev == EV_DIR ? 1 : ev == EV_ESQ ? -1 : 0;

    switch (tela) {
    case T_PREVIEW:
        if (ev == EV_K1) {
            printf("K1: foto!\r\n");
            tira_foto("K1", 1, 0);
        } else if (passo != 0) {
            troca_modo(passo);
            redesenhar = 1;
        } else if (ev == EV_OK) {
            menu_sel = ITEM_VOLTAR;
            vai_para(T_MENU);
        }
        break;
    case T_FOTO:
        vai_para(T_PREVIEW); /* qualquer botão volta ao preview */
        break;
    case T_MENU:
        if (passo != 0) {
            menu_sel = (menu_sel + passo + N_ITENS) % N_ITENS;
            redesenhar = 1;
        } else if (ev == EV_K1) {
            vai_para(T_PREVIEW);
        } else if (ev == EV_OK) {
            switch (menu_sel) {
            case ITEM_VOLTAR: vai_para(T_PREVIEW); break;
            case ITEM_GALERIA:
                if (sd_estado != FS_OK) {
                    monta_cartao();
                }
                galeria_slot = -1;
                vai_para(T_GALERIA);
                break;
            case ITEM_MODO: troca_modo(1); redesenhar = 1; break;
            case ITEM_INFO: vai_para(T_INFO); break;
            default:
                confirma = CONF_FORMATAR;
                vai_para(T_CONFIRMA);
                break;
            }
        }
        break;
    case T_GALERIA:
        if (ev == EV_K1) {
            vai_para(T_PREVIEW);
        } else if (passo != 0 && galeria_slot >= 0) {
            /* direita = mais velha, esquerda = mais nova */
            int s = fs_vizinho(galeria_slot, -passo);
            if (s >= 0) {
                galeria_slot = s;
                redesenhar = 1;
            }
        } else if (ev == EV_OK && galeria_slot >= 0 && sd_estado == FS_OK) {
            confirma = CONF_APAGAR;
            vai_para(T_CONFIRMA);
        }
        break;
    case T_CONFIRMA:
        if (ev == EV_OK) {
            executa_confirma();
        } else if (ev == EV_K1) {
            vai_para(confirma == CONF_APAGAR ? T_GALERIA : T_MENU);
        }
        break;
    case T_INFO:
        if (ev == EV_K1 || ev == EV_OK) {
            vai_para(T_MENU);
        }
        break;
    }
}

/* ------------------------------------------------------------ app */

void app_inicia(void)
{
    int i;
    /* A SRAM do domínio D2 (0x30000000) pode estar sem clock depois do reset. */
    __HAL_RCC_D2SRAM1_CLK_ENABLE();
    __HAL_RCC_D2SRAM2_CLK_ENABLE();
    __HAL_RCC_D2SRAM3_CLK_ENABLE();
    contador_inicia();

    /* Cache de dados: o ISP fica ~3x mais rápido. O DMA da câmera escreve direto na
     * RAM, por isso camera_captura() limpa/invalida o cache do buffer a cada quadro. */
    SCB_EnableDCache();

    isp_gama_lut(ISP_GAMA_PADRAO, lut_gama);
    for (i = 0; i < 256; i++) {
        lut_linear[i] = (uint8_t)i;
    }

    tela_inicia();
    gui_inicia(buf_fb);
    tela_mensagem("Camera PDI", GUI_AZUL, "Iniciando...", "camera e cartao SD");
    fb_pronto(1);

    camera_erro = camera_inicia(&camera_id);
    monta_cartao();
    redesenhar = 1;
}

static void imprime_status(void)
{
    static uint32_t quadros_antes = 0;
    uint32_t q = quadros_preview - quadros_antes;
    char sd[16];
    quadros_antes = quadros_preview;
    texto_sd(sd, sizeof sd);
    if (camera_erro == CAMERA_OK) {
        printf("status: camera OV7725 ok (PID 0x%04X) | preview %lu fps | %s | modo %s\r\n",
               camera_id.pid, (unsigned long)(q / 2u), sd, NOME_MODO[modo]);
    } else {
        printf("status: camera ERRO: %s | %s\r\n", camera_erro_texto(camera_erro), sd);
    }
}

static void aplica_ajuste(int arg)
{
    int t = arg / 10000;
    int c = (arg / 1000) % 10;
    int g = arg % 1000;
    if (arg < 0 || t < 0 || t >= N_TEMPS || c < 0 || c >= N_CONTS ||
        (g != 12 && g != 16 && g != 20)) {
        printf("AJUSTE invalido. Use: AJUSTE temp(0..3) contraste(0..2) gama(12,16,20)\r\n");
        return;
    }
    perfil_temp = (temp_t)t;
    perfil_cont = (cont_t)c;
    gama_x10 = g;
    isp_gama_lut((float)gama_x10 / 10.0f, lut_gama);
    printf("ISP ajustado na placa: temperatura %s | contraste %s | gama %d.%d\r\n",
           NOME_TEMP[perfil_temp], NOME_CONT[perfil_cont], gama_x10 / 10, gama_x10 % 10);
}

void app_laco(void)
{
    static uint32_t t_led = 0, t_vivo = 0, t_status = 0, n = 0;
    uint32_t agora = HAL_GetTick();
    evento_t ev;
    int arg;

    if (agora - t_led >= 500u) {
        t_led = agora;
        HAL_GPIO_TogglePin(LED_GPIO_Port, LED_Pin);
    }
    if (agora - t_vivo >= 1000u) {
        t_vivo = agora;
        n++;
        if (n % 10u == 1u) {
            printf("Camera PDI. Comandos: FOTO, FOTOISP, LISTA, SLOT n, AJUSTE t c g, PING, BOOT; "
                   "botoes: K1, ESQ, DIR, OK.\r\n");
        }
        printf("vivo %lu\r\n", (unsigned long)n);
    }
    if (agora - t_status >= 2000u) {
        t_status = agora;
        imprime_status();
    }

    ev = le_evento();
    if (ev != EV_NENHUM) {
        trata_evento(ev);
    }

    switch (usb_link_comando(&arg)) {
    case USB_CMD_FOTO_RAW: foto_raw(); break;
    case USB_CMD_FOTO_ISP: tira_foto("FOTOISP", 0, 1); break;
    case USB_CMD_LISTA: lista_fotos(); break;
    case USB_CMD_SLOT: envia_slot(arg); break;
    case USB_CMD_AJUSTE: aplica_ajuste(arg); break;
    default: break;
    }

    if (tela == T_FOTO && (int32_t)(HAL_GetTick() - foto_ate) >= 0) {
        vai_para(T_PREVIEW);
    }

    if (tela == T_PREVIEW && camera_erro == CAMERA_OK) {
        preview_quadro(); /* desenha sozinho a cada quadro */
    } else if (redesenhar) {
        redesenhar = 0;
        switch (tela) {
        case T_PREVIEW: desenha_sem_camera(); break;
        case T_MENU: desenha_menu(); break;
        case T_GALERIA: desenha_galeria(); break;
        case T_CONFIRMA: desenha_confirma(); break;
        case T_INFO: desenha_info(); break;
        case T_FOTO: break; /* desenhada em tira_foto() */
        }
        if (tela != T_FOTO) {
            fb_pronto(1);
        }
    }
    espelha(0);
}
