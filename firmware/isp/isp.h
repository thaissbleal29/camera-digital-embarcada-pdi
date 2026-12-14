/* isp.h — ISP da equipe portado de pc/isp.py para C.
 *
 * Código portável PC/MCU:
 *   - sem malloc: os buffers de imagem são do chamador (arrays estáticos);
 *     a biblioteca só tem um histograma estático de 2 KB para os percentis;
 *   - sem double: tudo em float (o STM32H7 tem FPU de precisão simples) ou inteiro.
 *
 * Representação intermediária (formato ISP_FMT_RGB16):
 *   3 canais uint16 intercalados (R,G,B,R,G,B,...), valor linear em ponto fixo
 *   onde 0 = 0,0 e ISP_UM (65535) = 1,0. É o equivalente dos arrays float32 em
 *   [0, 1] do Python, com 2 bytes por amostra em vez de 4
 *   (QVGA: 460.800 B em vez de 921.600 B).
 *
 * Ordem do pipeline (igual a pc/isp.py):
 *   RAW Bayer -> black level -> demosaico -> gama -> balanço de branco -> contraste
 *
 * O black level não gera uma imagem intermediária: como o RAW tem 8 bits, a etapa
 * vira uma LUT de 256 entradas (bruto -> normalizado) que o demosaico consulta
 * ao ler cada pixel. Economiza um buffer de 150 KB e dá o mesmo resultado.
 */
#ifndef ISP_H
#define ISP_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define ISP_UM 65535u /* 1,0 em ponto fixo nas amostras de 16 bits */

typedef enum {
    ISP_FMT_BAYER8 = 0, /* 1 byte por pixel, mosaico de Bayer cru */
    ISP_FMT_RGB16  = 1, /* 3 x uint16 por pixel, linear, 0..ISP_UM */
    ISP_FMT_RGB888 = 2, /* 3 x uint8 por pixel (R, G, B) */
    ISP_FMT_RGB565 = 3  /* 1 x uint16 por pixel, na ordem de bytes da CPU */
} isp_fmt_t;

/* Interface comum de imagem. Para RGB16/RGB565, data precisa estar alinhado a
 * 2 bytes (declare o buffer como uint16_t[] e converta o ponteiro). */
typedef struct {
    uint16_t w, h;
    uint8_t fmt;
    uint8_t *data;
} img_t;

/* Mesma ordem de PADROES em pc/isp.py. */
typedef enum { ISP_RGGB = 0, ISP_BGGR = 1, ISP_GRBG = 2, ISP_GBRG = 3 } isp_padrao_t;

typedef enum { ISP_WB_GRAY_WORLD = 0, ISP_WB_WHITE_PATCH = 1 } isp_wb_t;

typedef enum { ISP_CONTRASTE_ESTICAMENTO = 0, ISP_CONTRASTE_EQUALIZACAO = 1 } isp_contraste_t;

/* Tamanho em bytes de uma imagem w x h no formato fmt. */
uint32_t isp_tamanho(uint16_t w, uint16_t h, isp_fmt_t fmt);

/* ------------------------------------------------------------ black level */

/* Estima o nível de preto pelo percentil do RAW (pc: percentil 0,1 %). */
float isp_estima_preto(const img_t *raw, float percentil);

/* Monta a LUT bruto -> normalizado: clip(v - nivel, 0) / max(255 - nivel, 1),
 * em ponto fixo (0..ISP_UM). */
void isp_black_level_lut(float nivel, uint16_t lut[256]);

/* ------------------------------------------------------------ demosaico */

/* BAYER8 -> RGB16. Interpolação bilinear dos vizinhos da mesma cor, núcleo
 * [1 2 1; 2 4 2; 1 2 1], borda replicada. lut_preto pode ser NULL (sem black
 * level: v / 255). in e out NÃO podem ser o mesmo buffer. */
void isp_demosaico_bilinear(const img_t *in, img_t *out, isp_padrao_t padrao,
                            const uint16_t lut_preto[256]);

/* ------------------------------------------------------------ balanço de branco */

/* RGB16 -> RGB16 (pode ser in == out). Devolve os ganhos R, G, B em ganhos[]. */
void isp_wb_gray_world(const img_t *in, img_t *out, float ganhos[3]);
void isp_wb_white_patch(const img_t *in, img_t *out, float percentil, float ganhos[3]);
/* Aplica ganhos R, G e B fornecidos pelo chamador (pode ser in == out). */
void isp_wb_ganhos(const img_t *in, img_t *out, const float ganhos[3]);

/* ------------------------------------------------------------ contraste */

/* RGB16 -> RGB16 (pode ser in == out). Percentis sobre a luminância média
 * (R+G+B)/3; os mesmos limites nos 3 canais. Devolve lo e hi (0..1) em limites[]. */
void isp_contraste_esticamento(const img_t *in, img_t *out, float p_baixo, float p_alto,
                               float limites[2]);

/* RGB16 -> RGB16 (pode ser in == out). Equalização de histograma pela luminância:
 * a curva T[k] = (cdf[k] - cdf_min) / (n - cdf_min) sai do histograma de 256 níveis
 * de (R+G+B)/3 e é aplicada igual nos 3 canais (não desfaz o WB). Devolve a curva
 * (0..ISP_UM) em curva[]. */
void isp_equalizacao_histograma(const img_t *in, img_t *out, uint16_t curva[256]);

/* ------------------------------------------------------------ gama */

/* LUT de 256 entradas: round(255 * (i/255)^(1/gama)). */
void isp_gama_lut(float gama, uint8_t lut[256]);

/* RGB16 -> RGB16, RGB888 ou RGB565: quantiza para 8 bits e aplica a LUT.
 * RGB16 pode ser processado no próprio buffer (in == out). */
void isp_aplica_gama(const img_t *in, img_t *out, const uint8_t lut[256]);

/* ------------------------------------------------------------ pipeline */

typedef struct {
    isp_padrao_t padrao;
    float nivel_preto; /* < 0: estima pelo percentil 0,1 % */
    isp_wb_t wb;
    isp_contraste_t contraste;
    float gama;
} isp_config_t;

typedef struct {
    float nivel_preto;
    float ganhos_wb[3];
    float limites_contraste[2]; /* equalização: pontas da curva, T[0] e T[255] */
} isp_info_t;

/* Gama padrão do projeto (o mesmo GAMA_PADRAO de pc/isp.py). Era 2,2 (o do sRGB), mas
 * com o esticamento de contraste as fotos do OV7725 saíam claras e "leitosas"; 1,6 foi o
 * mais natural na comparação com os RAW da placa (ver o comentário em pc/isp.py). */
#define ISP_GAMA_PADRAO 1.6f

/* Configuração equivalente aos padrões de pc/isp.py: BGGR, preto estimado,
 * gama ISP_GAMA_PADRAO, gray world e esticamento de contraste. */
isp_config_t isp_config_padrao(void);

/* ISP completo: raw (BAYER8) -> trabalho (RGB16, buffer de rascunho) -> saida
 * (RGB888 ou RGB565). info pode ser NULL. */
void isp_pipeline(const img_t *raw, img_t *trabalho, img_t *saida,
                  const isp_config_t *cfg, isp_info_t *info);

#ifdef __cplusplus
}
#endif

#endif /* ISP_H */
