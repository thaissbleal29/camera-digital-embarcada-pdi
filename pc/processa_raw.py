"""processa_raw.py — aplica o ISP da equipe aos .raw capturados pela placa.

Uso (na pasta com os arquivos copiados do cartão SD):

    python processa_raw.py cena_00                # processa uma cena
    python processa_raw.py --todas                # processa todas as cena_*.raw
    python processa_raw.py cena_00 --testar-padroes
        -> gera uma imagem para cada padrão de Bayer (RGGB, BGGR, GRBG, GBRG);
           o certo é o que tiver cores naturais. Depois use --padrao XXXX.

Saídas, para cada cena, na pasta resultados/:
    cena_XX_isp.png      imagem final do ISP da equipe
    cena_XX_painel.png   painel: referência do sensor, cru, demosaico, WB, final + histogramas

Precisa de: numpy, opencv-python, matplotlib
"""

import argparse
import glob
import os

import cv2
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

import isp  # noqa: E402

PASTA_SAIDA = "resultados"


def carrega(prefixo):
    meta = isp.le_meta(prefixo + ".txt")
    w, h = int(meta["largura"]), int(meta["altura"])
    raw = isp.le_raw(prefixo + ".raw", w, h)
    ref = None
    if os.path.exists(prefixo + "_ref.bmp"):
        ref = cv2.cvtColor(cv2.imread(prefixo + "_ref.bmp"), cv2.COLOR_BGR2RGB)
    return raw, ref


def salva_rgb(caminho, rgb_uint8):
    cv2.imwrite(caminho, cv2.cvtColor(rgb_uint8, cv2.COLOR_RGB2BGR))


def para_8bits(rgb_float):
    return np.round(np.clip(rgb_float, 0, 1) * 255).astype(np.uint8)


def histograma(ax, rgb_uint8, titulo):
    for i, cor in enumerate(("r", "g", "b")):
        h = np.bincount(rgb_uint8[..., i].ravel(), minlength=256)
        ax.plot(h, color=cor, linewidth=0.8)
    ax.set_xlim(0, 255)
    ax.set_yticks([])
    ax.set_title(titulo, fontsize=9)


def painel(nome, raw, ref, etapas, final, info):
    imagens = []
    if ref is not None:
        imagens.append(("Sensor (ISP interno)", ref))
    imagens += [
        ("RAW cru", np.repeat(raw[..., None], 3, axis=2)),
        ("Demosaico", para_8bits(etapas["demosaico"])),
        ("+ Gama", para_8bits(etapas["gama"])),
        ("ISP da equipe (final)", final),
    ]
    n = len(imagens)
    fig, ax = plt.subplots(2, n, figsize=(3.2 * n, 5.4))
    for j, (titulo, img) in enumerate(imagens):
        ax[0, j].imshow(img)
        ax[0, j].set_title(titulo, fontsize=10)
        ax[0, j].axis("off")
        histograma(ax[1, j], img, "Histograma")
    g = info["ganhos_wb"]
    fig.suptitle(
        f"{nome} — preto={info['nivel_preto']:.1f}  "
        f"ganhos WB R/G/B = {g[0]:.2f} / {g[1]:.2f} / {g[2]:.2f}",
        fontsize=10,
    )
    fig.tight_layout()
    caminho = os.path.join(PASTA_SAIDA, f"{nome}_painel.png")
    fig.savefig(caminho, dpi=130)
    plt.close(fig)
    return caminho


def processa(prefixo, args):
    nome = os.path.basename(prefixo)
    raw, ref = carrega(prefixo)
    final, etapas, info = isp.pipeline(
        raw, padrao=args.padrao, nivel_preto=args.preto, wb=args.wb, gama=args.gama,
        contraste=args.contraste,
    )
    salva_rgb(os.path.join(PASTA_SAIDA, f"{nome}_isp.png"), final)
    caminho = painel(nome, raw, ref, etapas, final, info)
    g = info["ganhos_wb"]
    print(f"{nome}: preto={info['nivel_preto']:.1f} "
          f"WB=({g[0]:.2f}, {g[1]:.2f}, {g[2]:.2f}) -> {caminho}")


def testa_padroes(prefixo):
    nome = os.path.basename(prefixo)
    raw, _ = carrega(prefixo)
    fig, ax = plt.subplots(1, 4, figsize=(13, 3.4))
    for j, padrao in enumerate(isp.PADROES):
        final, _, _ = isp.pipeline(raw, padrao=padrao)
        ax[j].imshow(final)
        ax[j].set_title(padrao)
        ax[j].axis("off")
    fig.suptitle(f"{nome}: escolha o padrão com cores naturais", fontsize=10)
    fig.tight_layout()
    caminho = os.path.join(PASTA_SAIDA, f"{nome}_padroes.png")
    fig.savefig(caminho, dpi=120)
    plt.close(fig)
    print(f"Comparação de padrões salva em {caminho}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("prefixo", nargs="?", help="ex.: cena_00 (sem extensão)")
    ap.add_argument("--todas", action="store_true", help="processa todas as cena_*.raw")
    ap.add_argument("--padrao", default="BGGR", choices=isp.PADROES,
                    help="padrão do mosaico de Bayer (padrão: BGGR)")
    ap.add_argument("--preto", type=float, default=None,
                    help="nível de preto fixo (0-255); sem isso, estima sozinho")
    ap.add_argument("--wb", default="grayworld", choices=("grayworld", "whitepatch"))
    ap.add_argument("--gama", type=float, default=isp.GAMA_PADRAO)
    ap.add_argument("--contraste", default="esticamento", choices=("esticamento", "equalizacao"))
    ap.add_argument("--testar-padroes", action="store_true")
    args = ap.parse_args()

    os.makedirs(PASTA_SAIDA, exist_ok=True)
    if args.todas:
        prefixos = sorted(p[:-4] for p in glob.glob("cena_*.raw"))
        if not prefixos:
            ap.error("nenhum cena_*.raw nesta pasta")
    elif args.prefixo:
        prefixos = [args.prefixo]
    else:
        ap.error("informe uma cena (ex.: cena_00) ou use --todas")

    for p in prefixos:
        if args.testar_padroes:
            testa_padroes(p)
        else:
            processa(p, args)


if __name__ == "__main__":
    main()
