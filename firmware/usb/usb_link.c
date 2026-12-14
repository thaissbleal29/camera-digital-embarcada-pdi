/* usb_link.c — ver usb_link.h. */
#include "usb_link.h"

#include "main.h" /* HAL e CMSIS do projeto gerado pelo CubeIDE */
#include "usbd_cdc_if.h"

extern USBD_HandleTypeDef hUsbDeviceFS; /* criado pelo CubeIDE em usb_device.c */

#define MAGICO_BOOT 0xB007B007u
#define END_BOOTLOADER 0x1FF09800u /* bootloader de ROM do STM32H743 (AN2606) */
#define PEDACO 1000u               /* bytes por chamada de CDC_Transmit_FS */
#define TIMEOUT_MS 200u          /* texto (printf): se o PC não lê, desiste rápido */
#define TIMEOUT_IMAGEM_MS 2000u  /* imagem: cortar no meio estraga o quadro inteiro */
#define TELA_VALIDADE_MS 3000u   /* sem "TELA" do PC por este tempo: para de espelhar */
#define N_TECLAS 16u             /* fila de botões simulados (potência de 2) */

/* Sobrevive ao NVIC_SystemReset() porque o startup não zera a seção .noinit.
 * Fica na DTCM, cujo ECC é de 32 bits: escrever a palavra inteira basta para
 * inicializá-lo (na AXI SRAM o ECC é de 64 bits). */
static uint32_t pedido_boot __attribute__((section(".noinit")));

static volatile usb_cmd_t cmd_pendente = USB_CMD_NENHUM;
static volatile int cmd_arg = -1;
static char linha[32];
static uint32_t n_linha = 0;

/* Fila de botões: a interrupção do USB põe, o laço principal tira. */
static volatile uint8_t teclas[N_TECLAS];
static volatile uint32_t tecla_poe = 0, tecla_tira = 0;
static volatile uint32_t tela_ate = 0; /* HAL_GetTick() até quando espelhar a tela */
static volatile int tela_pedida = 0;

/* ================================================================ bootloader */

void usb_link_checa_bootloader(void)
{
    uint32_t pilha, entrada;
    int reset_por_software = (RCC->RSR & RCC_RSR_SFTRSTF) != 0u;

    RCC->RSR |= RCC_RSR_RMVF; /* limpa as causas de reset para o próximo boot */
    if (!reset_por_software) {
        /* Ao ligar a placa a RAM tem lixo e ECC ainda não inicializado: ler pode
         * dar erro de barramento. Só escreve (o que inicializa o ECC da palavra). */
        pedido_boot = 0;
        return;
    }
    if (pedido_boot != MAGICO_BOOT) {
        return;
    }
    pedido_boot = 0;
    /* Logo após o reset o chip está "limpo" (sem PLL, caches, USB nem
     * interrupções), que é o estado que o bootloader espera. */
    pilha = *(volatile uint32_t *)END_BOOTLOADER;
    entrada = *(volatile uint32_t *)(END_BOOTLOADER + 4u);
    __set_MSP(pilha);
    ((void (*)(void))entrada)();
}

static void reinicia_no_bootloader(void)
{
    pedido_boot = MAGICO_BOOT;
    __DSB();
    NVIC_SystemReset();
}

/* ================================================================ recepção */

static int igual(const char *a, const char *b)
{
    while (*a != '\0' && *a == *b) {
        a++;
        b++;
    }
    return *a == *b;
}

/* Se a linha começa com o comando (seguido de espaço ou fim), devolve o resto. */
static const char *comeca(const char *s, const char *cmd)
{
    while (*cmd != '\0') {
        if (*s++ != *cmd++) {
            return 0;
        }
    }
    if (*s == '\0') {
        return s;
    }
    if (*s != ' ') {
        return 0;
    }
    while (*s == ' ') {
        s++;
    }
    return s;
}

/* Número decimal; -1 se vazio ou inválido. */
static int numero(const char *s)
{
    int v = 0;
    if (*s == '\0') {
        return -1;
    }
    for (; *s != '\0'; s++) {
        if (*s < '0' || *s > '9' || v > 100000) {
            return -1;
        }
        v = v * 10 + (*s - '0');
    }
    return v;
}

/* Três inteiros separados por espaços. O valor empacotado cabe folgado em int. */
static int tres_numeros(const char *s)
{
    int v[3] = {0, 0, 0};
    int i;
    for (i = 0; i < 3; i++) {
        if (*s < '0' || *s > '9') {
            return -1;
        }
        while (*s >= '0' && *s <= '9') {
            v[i] = v[i] * 10 + (*s++ - '0');
        }
        if (i < 2) {
            if (*s != ' ') {
                return -1;
            }
            while (*s == ' ') {
                s++;
            }
        }
    }
    if (*s != '\0') {
        return -1;
    }
    return v[0] * 10000 + v[1] * 1000 + v[2];
}

static void poe_tecla(usb_tecla_t t)
{
    if (tecla_poe - tecla_tira < N_TECLAS) { /* fila cheia: descarta */
        teclas[tecla_poe % N_TECLAS] = (uint8_t)t;
        tecla_poe++;
    }
}

static void executa_linha(void)
{
    const char *resto;

    if (igual(linha, "BOOT")) {
        /* Tratado aqui mesmo, na interrupção: funciona até com o laço
         * principal ocupado num ISP demorado. */
        reinicia_no_bootloader();
    } else if (igual(linha, "PING")) {
        static const uint8_t PONG[] = "PONG\r\n";
        CDC_Transmit_FS((uint8_t *)PONG, sizeof PONG - 1u);
    } else if (igual(linha, "FOTO")) {
        cmd_pendente = USB_CMD_FOTO_RAW;
    } else if (igual(linha, "FOTOISP")) {
        cmd_pendente = USB_CMD_FOTO_ISP;
    } else if (igual(linha, "LISTA")) {
        cmd_pendente = USB_CMD_LISTA;
    } else if ((resto = comeca(linha, "SLOT")) != 0) {
        cmd_arg = numero(resto);
        cmd_pendente = USB_CMD_SLOT;
    } else if ((resto = comeca(linha, "AJUSTE")) != 0) {
        cmd_arg = tres_numeros(resto);
        cmd_pendente = USB_CMD_AJUSTE;
    } else if ((resto = comeca(linha, "TELA")) != 0) {
        tela_pedida = !igual(resto, "0");
        tela_ate = HAL_GetTick() + TELA_VALIDADE_MS;
    } else if (igual(linha, "K1")) {
        poe_tecla(USB_TECLA_K1);
    } else if (igual(linha, "ESQ")) {
        poe_tecla(USB_TECLA_ESQ);
    } else if (igual(linha, "DIR")) {
        poe_tecla(USB_TECLA_DIR);
    } else if (igual(linha, "OK")) {
        poe_tecla(USB_TECLA_OK);
    }
}

void usb_link_recebe(const uint8_t *buf, uint32_t len)
{
    uint32_t i;
    for (i = 0; i < len; i++) {
        char c = (char)buf[i];
        if (c == '\r' || c == '\n') {
            if (n_linha > 0u) {
                linha[n_linha] = '\0';
                executa_linha();
            }
            n_linha = 0;
        } else if (n_linha < sizeof linha - 1u) {
            linha[n_linha++] = c;
        }
    }
}

usb_cmd_t usb_link_comando(int *arg)
{
    usb_cmd_t c = cmd_pendente;
    if (arg != 0) {
        *arg = cmd_arg;
    }
    cmd_pendente = USB_CMD_NENHUM;
    return c;
}

usb_tecla_t usb_link_tecla(void)
{
    usb_tecla_t t;
    if (tecla_tira == tecla_poe) {
        return USB_TECLA_NENHUMA;
    }
    t = (usb_tecla_t)teclas[tecla_tira % N_TECLAS];
    tecla_tira++;
    return t;
}

int usb_link_tela_ativa(void)
{
    return tela_pedida && (int32_t)(tela_ate - HAL_GetTick()) > 0;
}

/* ================================================================ envio */

static int conectado(void)
{
    return hUsbDeviceFS.dev_state == USBD_STATE_CONFIGURED && hUsbDeviceFS.pClassData != NULL;
}

static int envia(const uint8_t *dados, uint32_t n, uint32_t timeout_ms)
{
    /* Cabo ligado mas nenhum programa com a porta COM aberta: o PC não lê e cada
     * envio esperaria TIMEOUT_MS. Depois do primeiro timeout, descarta na hora
     * até o PC voltar a ler (TxState livre). */
    static int travado = 0;
    USBD_CDC_HandleTypeDef *cdc;
    uint32_t t0;

    if (!conectado()) {
        return 0; /* sem PC: descarta em vez de travar o firmware */
    }
    cdc = (USBD_CDC_HandleTypeDef *)hUsbDeviceFS.pClassData;
    if (travado) {
        if (cdc->TxState != 0u) {
            return 0;
        }
        travado = 0;
    }
    while (n > 0u) {
        uint16_t pedaco = (uint16_t)(n > PEDACO ? PEDACO : n);
        t0 = HAL_GetTick();
        /* BUSY = o pedaço anterior ainda está saindo. */
        while (CDC_Transmit_FS((uint8_t *)dados, pedaco) == USBD_BUSY) {
            if (HAL_GetTick() - t0 > timeout_ms) {
                travado = 1;
                return 0;
            }
        }
        dados += pedaco;
        n -= pedaco;
    }
    /* Espera o último pedaço sair: o buffer é do chamador e pode sumir. */
    t0 = HAL_GetTick();
    while (cdc->TxState != 0u) {
        if (HAL_GetTick() - t0 > timeout_ms) {
            travado = 1;
            return 0;
        }
    }
    return 1;
}

int usb_link_envia(const uint8_t *dados, uint32_t n)
{
    return envia(dados, n, TIMEOUT_MS);
}

/* printf() -> porta COM. Substitui o _write "weak" do syscalls.c do CubeIDE. */
int _write(int arquivo, char *ptr, int len)
{
    (void)arquivo;
    usb_link_envia((const uint8_t *)ptr, (uint32_t)len);
    return len;
}

uint32_t usb_link_crc32(const uint8_t *dados, uint32_t n)
{
    uint32_t crc = 0xFFFFFFFFu;
    uint32_t i;
    int b;
    for (i = 0; i < n; i++) {
        crc ^= dados[i];
        for (b = 0; b < 8; b++) {
            crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
        }
    }
    return ~crc;
}

static void poe_u16(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}

static void poe_u32(uint8_t *p, uint32_t v)
{
    poe_u16(p, v);
    poe_u16(p + 2, v >> 16);
}

/* Quadro binário: mágico de 5 bytes ("@@IMG" ou "@@TLA") + cabeçalho + pixels. */
static int envia_quadro(const char *magico, const img_t *img)
{
    uint8_t cab[18];
    uint32_t n = isp_tamanho(img->w, img->h, (isp_fmt_t)img->fmt);
    int i;

    for (i = 0; i < 5; i++) {
        cab[i] = (uint8_t)magico[i];
    }
    poe_u16(cab + 5, img->w);
    poe_u16(cab + 7, img->h);
    cab[9] = img->fmt;
    poe_u32(cab + 10, n);
    poe_u32(cab + 14, usb_link_crc32(img->data, n));
    return envia(cab, sizeof cab, TIMEOUT_IMAGEM_MS) && envia(img->data, n, TIMEOUT_IMAGEM_MS);
}

int usb_link_envia_imagem(const img_t *img)
{
    return envia_quadro("@@IMG", img);
}

int usb_link_envia_tela(const uint16_t *fb, uint16_t w, uint16_t h)
{
    img_t img = {w, h, ISP_FMT_RGB565, (uint8_t *)fb};
    return envia_quadro("@@TLA", &img);
}
