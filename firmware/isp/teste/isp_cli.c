/* isp_cli.c — roda o ISP em C no PC, etapa por etapa, para comparar com pc/isp.py.
 *
 * Uso:
 *   isp_cli entrada.raw largura altura padrao wb gama preto prefixo_saida [contraste]
 *     padrao:    RGGB | BGGR | GRBG | GBRG
 *     wb:        grayworld | whitepatch
 *     preto:     nível fixo (0-255) ou -1 para estimar
 *     contraste: esticamento (padrão) | equalizacao
 *
 * Gera (formato binário cru, ordem da CPU):
 *   prefixo_demosaico.rgb16, prefixo_gama.rgb16, prefixo_wb.rgb16,
 *   prefixo_contraste.rgb16  (uint16 x 3)
 *   prefixo_final.rgb888                                                  (uint8 x 3)
 *   prefixo_final.ppm  a mesma imagem final em PPM, para abrir num visualizador
 *   prefixo_info.txt   nível de preto, ganhos, limites, LUTs e tempos por etapa
 *
 * Mesmas regras do firmware: sem malloc, buffers estáticos.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "../isp.h"

#define MAX_W 640
#define MAX_H 480

static uint8_t buf_raw[MAX_W * MAX_H];
static uint16_t buf_rgb16[MAX_W * MAX_H * 3];
static uint8_t buf_final[MAX_W * MAX_H * 3];

static int salva(const char *prefixo, const char *sufixo, const void *dados, size_t n)
{
    char nome[512];
    FILE *f;
    snprintf(nome, sizeof nome, "%s_%s", prefixo, sufixo);
    f = fopen(nome, "wb");
    if (f == NULL || fwrite(dados, 1, n, f) != n) {
        fprintf(stderr, "erro ao gravar %s\n", nome);
        if (f) fclose(f);
        return 0;
    }
    fclose(f);
    return 1;
}

/* PPM binário (P6): o formato mais simples que qualquer visualizador abre. */
static void salva_ppm(const char *prefixo, const img_t *img)
{
    char nome[512];
    FILE *f;
    size_t n = (size_t)img->w * img->h * 3u;
    snprintf(nome, sizeof nome, "%s_final.ppm", prefixo);
    f = fopen(nome, "wb");
    if (f == NULL) {
        fprintf(stderr, "erro ao gravar %s\n", nome);
        return;
    }
    fprintf(f, "P6\n%u %u\n255\n", img->w, img->h);
    if (fwrite(img->data, 1, n, f) != n) fprintf(stderr, "erro ao gravar %s\n", nome);
    fclose(f);
}

static float ms_desde(clock_t t0)
{
    return (float)(clock() - t0) * 1000.0f / (float)CLOCKS_PER_SEC;
}

int main(int argc, char **argv)
{
    static const char *NOMES[] = {"RGGB", "BGGR", "GRBG", "GBRG"};
    img_t raw, rgb, fim;
    isp_padrao_t padrao = ISP_BGGR;
    uint16_t lut_preto[256], curva[256];
    uint8_t lut_gama[256], lut_linear[256];
    float nivel, gama, ganhos[3], limites[2], t[5];
    int w, h, i, whitepatch, equalizacao;
    char nome[512];
    FILE *f;
    clock_t t0;

    if (argc != 9 && argc != 10) {
        fprintf(stderr,
                "uso: %s entrada.raw largura altura padrao wb gama preto prefixo [contraste]\n",
                argv[0]);
        return 2;
    }
    w = atoi(argv[2]);
    h = atoi(argv[3]);
    for (i = 0; i < 4; i++) {
        if (strcmp(argv[4], NOMES[i]) == 0) padrao = (isp_padrao_t)i;
    }
    whitepatch = strcmp(argv[5], "whitepatch") == 0;
    gama = (float)atof(argv[6]);
    nivel = (float)atof(argv[7]);
    equalizacao = argc == 10 && strcmp(argv[9], "equalizacao") == 0;
    if (w < 2 || h < 2 || w > MAX_W || h > MAX_H) {
        fprintf(stderr, "resolução inválida (máx. %dx%d)\n", MAX_W, MAX_H);
        return 2;
    }

    f = fopen(argv[1], "rb");
    if (f == NULL || fread(buf_raw, 1, (size_t)(w * h), f) != (size_t)(w * h)) {
        fprintf(stderr, "não consegui ler %d bytes de %s\n", w * h, argv[1]);
        return 1;
    }
    fclose(f);

    raw.w = (uint16_t)w; raw.h = (uint16_t)h; raw.fmt = ISP_FMT_BAYER8; raw.data = buf_raw;
    rgb.data = (uint8_t *)buf_rgb16;
    fim.fmt = ISP_FMT_RGB888; fim.data = buf_final;

    /* Mesma sequência de isp_pipeline(), parando para salvar cada etapa. */
    t0 = clock();
    if (nivel < 0.0f) nivel = isp_estima_preto(&raw, 0.1f);
    isp_black_level_lut(nivel, lut_preto);
    t[0] = ms_desde(t0);

    t0 = clock();
    isp_demosaico_bilinear(&raw, &rgb, padrao, lut_preto);
    t[1] = ms_desde(t0);
    salva(argv[8], "demosaico.rgb16", buf_rgb16, isp_tamanho(rgb.w, rgb.h, ISP_FMT_RGB16));

    t0 = clock();
    isp_gama_lut(gama, lut_gama);
    isp_aplica_gama(&rgb, &rgb, lut_gama);
    t[4] = ms_desde(t0);
    salva(argv[8], "gama.rgb16", buf_rgb16, isp_tamanho(rgb.w, rgb.h, ISP_FMT_RGB16));

    t0 = clock();
    if (whitepatch) isp_wb_white_patch(&rgb, &rgb, 99.0f, ganhos);
    else isp_wb_gray_world(&rgb, &rgb, ganhos);
    t[2] = ms_desde(t0);
    salva(argv[8], "wb.rgb16", buf_rgb16, isp_tamanho(rgb.w, rgb.h, ISP_FMT_RGB16));

    t0 = clock();
    if (equalizacao) {
        isp_equalizacao_histograma(&rgb, &rgb, curva);
        limites[0] = (float)curva[0] / (float)ISP_UM;
        limites[1] = (float)curva[255] / (float)ISP_UM;
    } else {
        isp_contraste_esticamento(&rgb, &rgb, 1.0f, 99.0f, limites);
    }
    t[3] = ms_desde(t0);
    salva(argv[8], "contraste.rgb16", buf_rgb16, isp_tamanho(rgb.w, rgb.h, ISP_FMT_RGB16));

    for (i = 0; i < 256; i++) lut_linear[i] = (uint8_t)i;
    isp_aplica_gama(&rgb, &fim, lut_linear);
    salva(argv[8], "final.rgb888", buf_final, isp_tamanho(fim.w, fim.h, ISP_FMT_RGB888));
    salva_ppm(argv[8], &fim);

    snprintf(nome, sizeof nome, "%s_info.txt", argv[8]);
    f = fopen(nome, "w");
    if (f == NULL) {
        fprintf(stderr, "erro ao gravar %s\n", nome);
        return 1;
    }
    fprintf(f, "nivel_preto=%.6f\n", (double)nivel);
    fprintf(f, "ganhos_wb=%.6f,%.6f,%.6f\n", (double)ganhos[0], (double)ganhos[1],
            (double)ganhos[2]);
    fprintf(f, "limites_contraste=%.6f,%.6f\n", (double)limites[0], (double)limites[1]);
    if (equalizacao) {
        fprintf(f, "curva_equalizacao=");
        for (i = 0; i < 256; i++) fprintf(f, "%u%s", curva[i], i < 255 ? "," : "\n");
    }
    fprintf(f, "lut_gama=");
    for (i = 0; i < 256; i++) fprintf(f, "%d%s", lut_gama[i], i < 255 ? "," : "\n");
    fprintf(f, "tempos_ms=%.2f,%.2f,%.2f,%.2f,%.2f\n", (double)t[0], (double)t[1],
            (double)t[2], (double)t[3], (double)t[4]);
    fclose(f);
    return 0;
}
