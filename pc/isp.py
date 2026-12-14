"""isp.py — pipeline ISP do projeto Câmera Digital Embarcada (referência em Python).

Cada função recebe e devolve arrays NumPy e é escrita de forma simples, para servir
de referência à versão em C que vai rodar no STM32H743.

Ordem do pipeline:
    RAW Bayer -> black level -> demosaico -> gama -> balanço de branco -> contraste
"""

import numpy as np

PADROES = ("RGGB", "BGGR", "GRBG", "GBRG")


# ---------------------------------------------------------------- leitura

def le_raw(caminho, largura, altura):
    """Lê um .raw de 8 bits por pixel (sem cabeçalho) como array altura x largura."""
    dados = np.fromfile(caminho, dtype=np.uint8)
    esperado = largura * altura
    if dados.size != esperado:
        raise ValueError(f"{caminho}: {dados.size} bytes, esperava {esperado}")
    return dados.reshape(altura, largura)


def le_meta(caminho_txt):
    """Lê o .txt de metadados gerado pela placa (chave=valor por linha)."""
    meta = {}
    with open(caminho_txt, encoding="utf-8") as f:
        for linha in f:
            if "=" in linha:
                k, v = linha.strip().split("=", 1)
                meta[k] = v
    return meta


# ---------------------------------------------------------------- etapas

def black_level(raw, nivel=None):
    """Subtrai o nível de preto. Se nivel=None, estima pelo percentil 0,1 %.

    Devolve float32 em [0, 1] e o nível usado.
    """
    raw = raw.astype(np.float32)
    if nivel is None:
        nivel = float(np.percentile(raw, 0.1))
    corrigido = np.clip(raw - nivel, 0, None) / max(255.0 - nivel, 1.0)
    return corrigido, nivel


def _mascaras(altura, largura, padrao):
    """Máscaras booleanas de onde estão R, G e B no mosaico."""
    padrao = padrao.upper()
    if padrao not in PADROES:
        raise ValueError(f"padrão {padrao} inválido, use um de {PADROES}")
    m = {c: np.zeros((altura, largura), bool) for c in "RGB"}
    for i, cor in enumerate(padrao):
        lin, col = divmod(i, 2)
        m[cor][lin::2, col::2] = True
    return m


def _conv3x3(img, k):
    """Convolução 3x3 com borda replicada (só NumPy, sem SciPy)."""
    p = np.pad(img, 1, mode="edge")
    h, w = img.shape
    saida = np.zeros_like(img)
    for dy in range(3):
        for dx in range(3):
            if k[dy, dx]:
                saida += k[dy, dx] * p[dy:dy + h, dx:dx + w]
    return saida


def demosaico_bilinear(bayer, padrao="BGGR"):
    """Reconstrói RGB por interpolação bilinear dos vizinhos da mesma cor.

    Para cada canal: espalha as amostras existentes com um núcleo de média e divide
    pelo número de amostras que caíram em cada posição. Os pixels que já têm a cor
    mantêm o valor original.
    """
    h, w = bayer.shape
    masc = _mascaras(h, w, padrao)
    k = np.array([[1, 2, 1], [2, 4, 2], [1, 2, 1]], np.float32)
    rgb = np.zeros((h, w, 3), np.float32)
    for c, cor in enumerate("RGB"):
        amostras = np.where(masc[cor], bayer, 0).astype(np.float32)
        soma = _conv3x3(amostras, k)
        peso = _conv3x3(masc[cor].astype(np.float32), k)
        canal = soma / np.maximum(peso, 1e-6)
        rgb[..., c] = np.where(masc[cor], bayer, canal)
    return rgb


def wb_gray_world(rgb):
    """Gray world: assume que a média da cena é cinza; ajusta R e B ao verde."""
    medias = rgb.reshape(-1, 3).mean(axis=0)
    ganhos = medias[1] / np.maximum(medias, 1e-6)
    return np.clip(rgb * ganhos, 0, 1), ganhos


def wb_white_patch(rgb, percentil=99.0):
    """White patch: o ponto mais claro (percentil alto, por robustez) vira branco."""
    topo = np.percentile(rgb.reshape(-1, 3), percentil, axis=0)
    ganhos = topo.max() / np.maximum(topo, 1e-6)
    return np.clip(rgb * ganhos, 0, 1), ganhos


def contraste_esticamento(rgb, p_baixo=1.0, p_alto=99.0):
    """Estica o histograma: percentil baixo -> 0 e percentil alto -> 1.

    Usa os mesmos limites nos três canais para não desfazer o balanço de branco.
    """
    lum = rgb.mean(axis=2)
    lo, hi = np.percentile(lum, [p_baixo, p_alto])
    return np.clip((rgb - lo) / max(hi - lo, 1e-6), 0, 1), (lo, hi)


def equalizacao_histograma(rgb):
    """Equalização de histograma pela luminância (alternativa ao esticamento).

    A curva vem do histograma de 256 níveis da luminância (R+G+B)/3:
        T[k] = (cdf[k] - cdf_min) / (n - cdf_min)
    e a MESMA curva é aplicada aos três canais, pelo mesmo motivo do esticamento:
    equalizar cada canal separado desfaz o balanço de branco e muda as cores.
    Saída quantizada em 256 níveis (é uma LUT). Devolve a imagem e a curva T.
    """
    lum = rgb.mean(axis=2)
    idx_lum = np.round(np.clip(lum, 0, 1) * 255).astype(np.int64)
    cdf = np.cumsum(np.bincount(idx_lum.ravel(), minlength=256))
    cdf_min = cdf[cdf > 0][0]
    den = max(int(cdf[-1] - cdf_min), 1)
    curva = np.clip((cdf - cdf_min) / den, 0, 1).astype(np.float32)
    idx = np.round(np.clip(rgb, 0, 1) * 255).astype(np.int64)
    return curva[idx], curva


# Gama padrão do projeto (o mesmo ISP_GAMA_PADRAO de firmware/isp/isp.h). Era 2,2 (o do
# sRGB), mas com o esticamento de contraste p1/p99 as fotos do OV7725 saíam claras e
# "leitosas": os tons médios lineares ficam em 0,3-0,45 e o 2,2 os levava a 0,65-0,75.
# Com 1,6 o rosto e os objetos ficam com cor e a parede continua branca (comparado nos
# RAW cena_13 a cena_17, 2026-12-07).
GAMA_PADRAO = 1.6


def gama_lut(gama=GAMA_PADRAO):
    """Tabela de 256 entradas: saída = entrada^(1/gama). É assim que o MCU vai fazer."""
    x = np.arange(256, dtype=np.float32) / 255.0
    return np.round(255.0 * x ** (1.0 / gama)).astype(np.uint8)


def aplica_gama(rgb, gama=GAMA_PADRAO):
    """Converte para 8 bits e aplica a correção de gama pela LUT."""
    lut = gama_lut(gama)
    return lut[np.round(np.clip(rgb, 0, 1) * 255).astype(np.uint8)]


# ---------------------------------------------------------------- pipeline

def pipeline(raw, padrao="BGGR", nivel_preto=None, wb="grayworld", gama=GAMA_PADRAO,
             contraste="esticamento"):
    """Executa o ISP completo e devolve a imagem final (uint8) e as intermediárias.

    contraste: "esticamento" (percentis 1 %/99 %) ou "equalizacao" (histograma).
    """
    etapas = {}
    norm, nivel = black_level(raw, nivel_preto)
    rgb = demosaico_bilinear(norm, padrao)
    etapas["demosaico"] = rgb.copy()
    # A LUT quantiza para 8 bits, como no firmware; volta a float para as etapas seguintes.
    rgb = aplica_gama(rgb, gama).astype(np.float32) / 255.0
    etapas["gama"] = rgb.copy()
    if wb == "whitepatch":
        rgb, ganhos = wb_white_patch(rgb)
    else:
        rgb, ganhos = wb_gray_world(rgb)
    etapas["wb"] = rgb.copy()
    if contraste == "equalizacao":
        rgb, curva = equalizacao_histograma(rgb)
        limites = (float(curva[0]), float(curva[-1]))  # sem lo/hi: guarda as pontas da curva
    else:
        rgb, limites = contraste_esticamento(rgb)
    etapas["contraste"] = rgb.copy()
    final = np.round(np.clip(rgb, 0, 1) * 255).astype(np.uint8)
    info = {"nivel_preto": nivel, "ganhos_wb": ganhos, "limites_contraste": limites}
    return final, etapas, info
