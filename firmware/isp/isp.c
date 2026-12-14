/* isp.c — implementação do ISP (port de pc/isp.py). Ver isp.h. */
#include "isp.h"

#include <math.h>
#include <stddef.h>
#include <string.h>

#define EPS 1e-6f /* mesmo 1e-6 do np.maximum(..., 1e-6) do Python */

/* Histograma usado pelos percentis. Único estado global da biblioteca (2 KB). */
static uint32_t hist[512];

uint32_t isp_tamanho(uint16_t w, uint16_t h, isp_fmt_t fmt)
{
    uint32_t n = (uint32_t)w * h;
    switch (fmt) {
    case ISP_FMT_BAYER8: return n;
    case ISP_FMT_RGB16:  return n * 6u;
    case ISP_FMT_RGB888: return n * 3u;
    case ISP_FMT_RGB565: return n * 2u;
    }
    return 0;
}

/* ================================================================ percentis
 *
 * np.percentile (método "linear") ordena os n valores e interpola na posição
 * p/100 * (n - 1). Ordenar 76.800 valores exigiria outro buffer, então aqui o
 * k-ésimo menor valor é achado por histograma, sem copiar nada:
 *   1a passada: conta pelos bits altos (chave >> 9) e acha o grupo do k-ésimo;
 *   2a passada: conta pelos 9 bits baixos só dentro desse grupo.
 * O resultado é exato (não é aproximação por faixas).
 */

#define MODO_SOMA 3 /* chave = R + G + B (luminância x 3); 0..2 = um canal */

static uint32_t chave(const uint16_t *px, int modo)
{
    if (modo == MODO_SOMA) {
        return (uint32_t)px[0] + px[1] + px[2]; /* até 196.605: cabe em 18 bits */
    }
    return px[modo];
}

/* k-ésimo menor valor (k começa em 0) entre as n chaves de uma imagem RGB16. */
static uint32_t k_esimo_rgb16(const uint16_t *v, uint32_t n, int modo, uint32_t k)
{
    uint32_t i, b, alto;

    memset(hist, 0, sizeof hist);
    for (i = 0; i < n; i++) {
        hist[chave(v + 3u * i, modo) >> 9]++;
    }
    for (b = 0; k >= hist[b]; b++) {
        k -= hist[b];
    }
    alto = b;

    memset(hist, 0, sizeof hist);
    for (i = 0; i < n; i++) {
        uint32_t c = chave(v + 3u * i, modo);
        if ((c >> 9) == alto) {
            hist[c & 511u]++;
        }
    }
    for (b = 0; k >= hist[b]; b++) {
        k -= hist[b];
    }
    return (alto << 9) | b;
}

/* Interpolação linear entre o i-ésimo e o (i+1)-ésimo, como o NumPy. */
static float percentil_rgb16(const uint16_t *v, uint32_t n, int modo, float p)
{
    float pos = p / 100.0f * (float)(n - 1u);
    uint32_t i = (uint32_t)pos;
    float t = pos - (float)i;
    uint32_t a = k_esimo_rgb16(v, n, modo, i);
    uint32_t b = (t > 0.0f && i + 1u < n) ? k_esimo_rgb16(v, n, modo, i + 1u) : a;
    return (float)a + t * (float)(b - a);
}

/* ================================================================ black level */

float isp_estima_preto(const img_t *raw, float percentil)
{
    uint32_t n = (uint32_t)raw->w * raw->h;
    uint32_t i, k, a, b;
    float pos, t;

    /* RAW de 8 bits: um histograma de 256 posições já dá a ordenação inteira. */
    memset(hist, 0, sizeof hist);
    for (i = 0; i < n; i++) {
        hist[raw->data[i]]++;
    }

    pos = percentil / 100.0f * (float)(n - 1u);
    k = (uint32_t)pos;
    t = pos - (float)k;

    /* a = k-ésimo valor; b = (k+1)-ésimo */
    for (a = 0; k >= hist[a]; a++) {
        k -= hist[a];
    }
    b = (k + 1u < hist[a]) ? a : a + 1u;
    while (b < 255u && hist[b] == 0u) {
        b++;
    }
    return (float)a + t * (float)(b - a);
}

void isp_black_level_lut(float nivel, uint16_t lut[256])
{
    float den = 255.0f - nivel;
    int i;

    if (den < 1.0f) {
        den = 1.0f;
    }
    for (i = 0; i < 256; i++) {
        float x = ((float)i - nivel) / den;
        if (x < 0.0f) {
            x = 0.0f;
        } else if (x > 1.0f) {
            x = 1.0f;
        }
        lut[i] = (uint16_t)(x * (float)ISP_UM + 0.5f);
    }
}

/* ================================================================ demosaico */

/* Cor (0 = R, 1 = G, 2 = B) de cada posição do bloco 2x2, por padrão:
 * índice = (linha % 2) * 2 + (coluna % 2). */
static const uint8_t COR[4][4] = {
    {0, 1, 1, 2}, /* RGGB */
    {2, 1, 1, 0}, /* BGGR */
    {1, 0, 2, 1}, /* GRBG */
    {1, 2, 0, 1}, /* GBRG */
};

static const uint8_t NUCLEO[3][3] = {{1, 2, 1}, {2, 4, 2}, {1, 2, 1}};

static int limita(int v, int max)
{
    return v < 0 ? 0 : (v > max ? max : v);
}

void isp_demosaico_bilinear(const img_t *in, img_t *out, isp_padrao_t padrao,
                            const uint16_t lut_preto[256])
{
    const int w = in->w, h = in->h;
    const uint8_t *raw = in->data;
    const uint8_t *cor = COR[padrao];
    uint16_t *rgb = (uint16_t *)(void *)out->data;
    uint16_t lut_id[256];
    int x, y, dy, dx, c;

    if (lut_preto == NULL) {
        isp_black_level_lut(0.0f, lut_id);
        lut_preto = lut_id;
    }
    out->w = in->w;
    out->h = in->h;
    out->fmt = ISP_FMT_RGB16;

    for (y = 0; y < h; y++) {
        for (x = 0; x < w; x++) {
            uint32_t soma[3] = {0, 0, 0};
            uint32_t peso[3] = {0, 0, 0};
            uint8_t propria = cor[((y & 1) << 1) | (x & 1)];
            uint16_t *px = rgb + 3u * ((uint32_t)y * (uint32_t)w + (uint32_t)x);

            /* Varre a janela 3x3 uma vez, somando cada vizinho no canal da sua
             * cor. Coordenadas limitadas à imagem = borda replicada (np.pad
             * mode="edge"), inclusive para saber a cor do vizinho. */
            for (dy = -1; dy <= 1; dy++) {
                int yy = limita(y + dy, h - 1);
                for (dx = -1; dx <= 1; dx++) {
                    int xx = limita(x + dx, w - 1);
                    uint8_t cv = cor[((yy & 1) << 1) | (xx & 1)];
                    uint32_t k = NUCLEO[dy + 1][dx + 1];
                    soma[cv] += k * lut_preto[raw[(uint32_t)yy * (uint32_t)w + (uint32_t)xx]];
                    peso[cv] += k;
                }
            }
            for (c = 0; c < 3; c++) {
                if (c == propria) {
                    px[c] = lut_preto[raw[(uint32_t)y * (uint32_t)w + (uint32_t)x]]; /* mantém o original */
                } else {
                    /* peso > 0 sempre: em qualquer janela 3x3 de um mosaico 2x2
                     * aparecem as três cores. */
                    px[c] = (uint16_t)((soma[c] + peso[c] / 2u) / peso[c]);
                }
            }
        }
    }
}

/* ================================================================ balanço de branco */

static void aplica_ganhos(const img_t *in, img_t *out, const float g[3])
{
    uint32_t n = (uint32_t)in->w * in->h * 3u;
    const uint16_t *src = (const uint16_t *)(const void *)in->data;
    uint16_t *dst = (uint16_t *)(void *)out->data;
    uint32_t i;

    out->w = in->w;
    out->h = in->h;
    out->fmt = ISP_FMT_RGB16;
    for (i = 0; i < n; i++) {
        float v = (float)src[i] * g[i % 3u] + 0.5f; /* clip(rgb * ganhos, 0, 1) */
        dst[i] = v >= (float)ISP_UM ? (uint16_t)ISP_UM : (uint16_t)v;
    }
}

void isp_wb_ganhos(const img_t *in, img_t *out, const float ganhos[3])
{
    aplica_ganhos(in, out, ganhos);
}

void isp_wb_gray_world(const img_t *in, img_t *out, float ganhos[3])
{
    uint32_t n = (uint32_t)in->w * in->h;
    const uint16_t *v = (const uint16_t *)(const void *)in->data;
    uint64_t soma[3] = {0, 0, 0};
    float media[3];
    uint32_t i;
    int c;

    for (i = 0; i < n; i++) {
        soma[0] += v[3u * i];
        soma[1] += v[3u * i + 1u];
        soma[2] += v[3u * i + 2u];
    }
    for (c = 0; c < 3; c++) {
        media[c] = (float)soma[c] / ((float)n * (float)ISP_UM);
    }
    for (c = 0; c < 3; c++) {
        ganhos[c] = media[1] / (media[c] > EPS ? media[c] : EPS);
    }
    aplica_ganhos(in, out, ganhos);
}

void isp_wb_white_patch(const img_t *in, img_t *out, float percentil, float ganhos[3])
{
    uint32_t n = (uint32_t)in->w * in->h;
    const uint16_t *v = (const uint16_t *)(const void *)in->data;
    float topo[3], maior = 0.0f;
    int c;

    for (c = 0; c < 3; c++) {
        topo[c] = percentil_rgb16(v, n, c, percentil) / (float)ISP_UM;
        if (topo[c] > maior) {
            maior = topo[c];
        }
    }
    for (c = 0; c < 3; c++) {
        ganhos[c] = maior / (topo[c] > EPS ? topo[c] : EPS);
    }
    aplica_ganhos(in, out, ganhos);
}

/* ================================================================ contraste */

void isp_contraste_esticamento(const img_t *in, img_t *out, float p_baixo, float p_alto,
                               float limites[2])
{
    uint32_t n = (uint32_t)in->w * in->h;
    const uint16_t *src = (const uint16_t *)(const void *)in->data;
    uint16_t *dst = (uint16_t *)(void *)out->data;
    /* lum = (R+G+B)/3: o percentil da soma dividido por 3 é o percentil da média. */
    float lo = percentil_rgb16(src, n, MODO_SOMA, p_baixo) / (3.0f * (float)ISP_UM);
    float hi = percentil_rgb16(src, n, MODO_SOMA, p_alto) / (3.0f * (float)ISP_UM);
    float escala = 1.0f / (hi - lo > EPS ? hi - lo : EPS);
    float lo_q = lo * (float)ISP_UM; /* lo já em ponto fixo */
    uint32_t i;

    limites[0] = lo;
    limites[1] = hi;
    out->w = in->w;
    out->h = in->h;
    out->fmt = ISP_FMT_RGB16;
    for (i = 0; i < 3u * n; i++) {
        /* clip((v - lo) / (hi - lo), 0, 1), tudo em unidades de ISP_UM */
        float v = ((float)src[i] - lo_q) * escala + 0.5f;
        dst[i] = v <= 0.0f ? 0u : (v >= (float)ISP_UM ? (uint16_t)ISP_UM : (uint16_t)v);
    }
}

void isp_equalizacao_histograma(const img_t *in, img_t *out, uint16_t curva[256])
{
    uint32_t n = (uint32_t)in->w * in->h;
    const uint16_t *src = (const uint16_t *)(const void *)in->data;
    uint16_t *dst = (uint16_t *)(void *)out->data;
    uint32_t i, acc, cdf_min, den;
    int k;

    /* histograma de round(lum * 255), com lum = (R+G+B) / (3 * ISP_UM) */
    memset(hist, 0, 256u * sizeof hist[0]);
    for (i = 0; i < n; i++) {
        uint32_t soma = (uint32_t)src[3u * i] + src[3u * i + 1u] + src[3u * i + 2u];
        hist[(soma * 255u + 3u * ISP_UM / 2u) / (3u * ISP_UM)]++;
    }
    for (k = 0; hist[k] == 0u; k++) {
    }
    cdf_min = hist[k]; /* cdf no primeiro nível que aparece */
    den = n - cdf_min > 0u ? n - cdf_min : 1u;

    acc = 0;
    for (k = 0; k < 256; k++) {
        acc += hist[k];
        /* até cdf_min a curva é 0 (no Python: clip de um valor <= 0) */
        curva[k] = acc <= cdf_min
                       ? 0u
                       : (uint16_t)((float)(acc - cdf_min) / (float)den * (float)ISP_UM + 0.5f);
    }

    out->w = in->w;
    out->h = in->h;
    out->fmt = ISP_FMT_RGB16;
    for (i = 0; i < 3u * n; i++) {
        dst[i] = curva[((uint32_t)src[i] * 255u + ISP_UM / 2u) / ISP_UM];
    }
}

/* ================================================================ gama */

void isp_gama_lut(float gama, uint8_t lut[256])
{
    float expoente = 1.0f / gama;
    int i;

    for (i = 0; i < 256; i++) {
        lut[i] = (uint8_t)(255.0f * powf((float)i / 255.0f, expoente) + 0.5f);
    }
}

void isp_aplica_gama(const img_t *in, img_t *out, const uint8_t lut[256])
{
    uint32_t n = (uint32_t)in->w * in->h;
    const uint16_t *src = (const uint16_t *)(const void *)in->data;
    uint32_t i;

    out->w = in->w;
    out->h = in->h;
    for (i = 0; i < n; i++) {
        /* round(v * 255) com v em [0, 1] -> índice da LUT */
        uint8_t r = lut[((uint32_t)src[3u * i] * 255u + ISP_UM / 2u) / ISP_UM];
        uint8_t g = lut[((uint32_t)src[3u * i + 1u] * 255u + ISP_UM / 2u) / ISP_UM];
        uint8_t b = lut[((uint32_t)src[3u * i + 2u] * 255u + ISP_UM / 2u) / ISP_UM];
        if (out->fmt == ISP_FMT_RGB16) {
            uint16_t *dst = (uint16_t *)(void *)out->data;
            dst[3u * i] = (uint16_t)((uint16_t)r * 257u);
            dst[3u * i + 1u] = (uint16_t)((uint16_t)g * 257u);
            dst[3u * i + 2u] = (uint16_t)((uint16_t)b * 257u);
        } else if (out->fmt == ISP_FMT_RGB565) {
            ((uint16_t *)(void *)out->data)[i] =
                (uint16_t)(((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3));
        } else {
            out->data[3u * i] = r;
            out->data[3u * i + 1u] = g;
            out->data[3u * i + 2u] = b;
        }
    }
}

/* ================================================================ pipeline */

isp_config_t isp_config_padrao(void)
{
    isp_config_t cfg;
    cfg.padrao = ISP_BGGR;
    cfg.nivel_preto = -1.0f;
    cfg.wb = ISP_WB_GRAY_WORLD;
    cfg.contraste = ISP_CONTRASTE_ESTICAMENTO;
    cfg.gama = ISP_GAMA_PADRAO;
    return cfg;
}

void isp_pipeline(const img_t *raw, img_t *trabalho, img_t *saida,
                  const isp_config_t *cfg, isp_info_t *info)
{
    uint16_t lut_preto[256];
    uint8_t lut_gama[256];
    uint8_t lut_linear[256];
    int i;
    isp_info_t local;

    if (info == NULL) {
        info = &local;
    }
    info->nivel_preto = cfg->nivel_preto < 0.0f ? isp_estima_preto(raw, 0.1f)
                                                : cfg->nivel_preto;
    isp_black_level_lut(info->nivel_preto, lut_preto);
    isp_demosaico_bilinear(raw, trabalho, cfg->padrao, lut_preto);
    isp_gama_lut(cfg->gama, lut_gama);
    isp_aplica_gama(trabalho, trabalho, lut_gama);
    if (cfg->wb == ISP_WB_WHITE_PATCH) {
        isp_wb_white_patch(trabalho, trabalho, 99.0f, info->ganhos_wb);
    } else {
        isp_wb_gray_world(trabalho, trabalho, info->ganhos_wb);
    }
    if (cfg->contraste == ISP_CONTRASTE_EQUALIZACAO) {
        uint16_t curva[256];
        isp_equalizacao_histograma(trabalho, trabalho, curva);
        info->limites_contraste[0] = (float)curva[0] / (float)ISP_UM;
        info->limites_contraste[1] = (float)curva[255] / (float)ISP_UM;
    } else {
        isp_contraste_esticamento(trabalho, trabalho, 1.0f, 99.0f, info->limites_contraste);
    }
    for (i = 0; i < 256; i++) {
        lut_linear[i] = (uint8_t)i;
    }
    isp_aplica_gama(trabalho, saida, lut_linear);
}
