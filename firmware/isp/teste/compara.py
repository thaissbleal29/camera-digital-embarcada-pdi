"""compara.py — confere se o ISP em C (firmware/isp) dá o mesmo resultado que pc/isp.py.

Compila o firmware/isp/teste/isp_cli.c para o PC, roda as duas versões sobre o mesmo
RAW e compara etapa por etapa (demosaico, gama, WB, contraste, final) e as estatísticas
(nível de preto, ganhos de WB, limites do contraste, LUT de gama).

Uso (de qualquer pasta):
    python firmware/isp/teste/compara.py
        -> RAW sintético, os 4 padrões de Bayer x os 2 balanços de branco
    python firmware/isp/teste/compara.py --raw cena_00.raw
        -> RAW de verdade capturado pela placa (lê largura/altura do cena_00.txt)

Compilador: --cc "gcc" (padrão: variável CC, senão gcc, clang ou `python -m ziglang cc`).
Precisa de: numpy (não precisa de OpenCV).
"""

import argparse
import glob
import os
import shutil
import subprocess
import sys

import numpy as np

AQUI = os.path.dirname(os.path.abspath(__file__))
RAIZ = os.path.abspath(os.path.join(AQUI, "..", "..", ".."))
sys.path.insert(0, os.path.join(RAIZ, "pc"))
import isp  # noqa: E402  (pc/isp.py, a referência)

PASTA_SAIDA = os.path.join(AQUI, "saida")
# No Windows, não abre uma janela de console para cada programa chamado (gcc, isp_cli):
# importante quando roda pela interface.
SEM_JANELA = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
EXE = os.path.join(PASTA_SAIDA, "isp_cli.exe" if os.name == "nt" else "isp_cli")

# Tolerâncias, em níveis de 8 bits (0-255).
TOL_LINEAR = 1.0  # demosaico, WB e contraste: diferença máxima
TOL_INDICE = 1    # valor de 8 bits que entra na LUT de gama: diferença máxima
PSNR_MIN = 60.0   # imagem final, depois do gama (dB)
PSNR_MIN_EQ = 50.0  # idem com equalização: duas LUTs com degraus em sequência


# ---------------------------------------------------------------- compilação

def _prepara_compilador(cmd):
    """Inclui as DLLs do MinGW no PATH, inclusive em instalações como msys64(1)."""
    executavel = cmd[0]
    if os.path.isfile(executavel):
        pasta = os.path.dirname(os.path.abspath(executavel))
        caminhos = os.environ.get("PATH", "").split(os.pathsep)
        if os.path.normcase(pasta) not in {os.path.normcase(p) for p in caminhos}:
            os.environ["PATH"] = pasta + os.pathsep + os.environ.get("PATH", "")
    return cmd


def acha_compilador(cc):
    if cc:
        return _prepara_compilador(cc.split())
    if os.environ.get("CC"):
        return _prepara_compilador(os.environ["CC"].split())
    for nome in ("gcc", "clang"):
        if shutil.which(nome):
            return [nome]
    # O atalho da interface pode ser aberto fora do terminal MSYS2. Nesse caso o
    # GCC existe, mas não está no PATH. O curinga também encontra C:\msys64(1).
    if os.name == "nt":
        instalacoes = sorted(glob.glob(r"C:\msys64*\ucrt64\bin\gcc.exe"))
        if instalacoes:
            return _prepara_compilador([instalacoes[0]])
    try:
        import ziglang  # noqa: F401  (pip install ziglang)
        return [sys.executable, "-m", "ziglang", "cc"]
    except ImportError:
        sys.exit("Nenhum compilador C encontrado. Instale o gcc (MSYS2/MinGW) ou rode "
                 "`pip install ziglang`, ou passe --cc.")


def compila(cc):
    os.makedirs(PASTA_SAIDA, exist_ok=True)
    fontes = [os.path.join(AQUI, "isp_cli.c"), os.path.join(AQUI, "..", "isp.c")]
    cmd = acha_compilador(cc) + [
        "-std=c99", "-O2", "-Wall", "-Wextra", "-Wdouble-promotion", "-Wconversion", "-Wsign-conversion",
        "-o", EXE, *fontes, "-lm",
    ]
    print("Compilando:", " ".join(cmd))
    r = subprocess.run(cmd, capture_output=True, text=True, creationflags=SEM_JANELA)
    if r.stdout or r.stderr:
        print(r.stdout + r.stderr)
    if r.returncode != 0:
        sys.exit("Falha na compilação.")


# ---------------------------------------------------------------- RAW sintético

def cena_sintetica(largura=320, altura=240):
    """Imagem RGB conhecida em [0, 1] (espaço com gama, como uma foto comum)."""
    y, x = np.mgrid[0:altura, 0:largura].astype(np.float32)
    img = np.empty((altura, largura, 3), np.float32)
    # fundo: degradês suaves
    img[..., 0] = 0.2 + 0.6 * x / largura
    img[..., 1] = 0.3 + 0.5 * y / altura
    img[..., 2] = 0.6 - 0.4 * x / largura
    # carta de cores 6x4 (valores aproximados de um ColorChecker)
    cores = np.array([
        [115, 82, 68], [194, 150, 130], [98, 122, 157], [87, 108, 67], [133, 128, 177],
        [103, 189, 170], [214, 126, 44], [80, 91, 166], [193, 90, 99], [94, 60, 108],
        [157, 188, 64], [224, 163, 46], [56, 61, 150], [70, 148, 73], [175, 54, 60],
        [231, 199, 31], [187, 86, 149], [8, 133, 161], [243, 243, 242], [200, 200, 200],
        [160, 160, 160], [122, 122, 121], [85, 85, 85], [52, 52, 52]], np.float32) / 255
    lado = 30
    for i, cor in enumerate(cores):
        lin, col = divmod(i, 6)
        y0, x0 = 20 + lin * (lado + 6), 20 + col * (lado + 6)
        img[y0:y0 + lado, x0:x0 + lado] = cor
    # rampa de cinza e um círculo claro (bordas fortes para o demosaico)
    img[180:220, 20:300] = np.linspace(0, 1, 280, dtype=np.float32)[None, :, None]
    img[np.hypot(x - 270, y - 80) < 30] = (0.95, 0.9, 0.8)
    return img


def mosaico(rgb_lin, padrao):
    h, w, _ = rgb_lin.shape
    bayer = np.zeros((h, w), np.float32)
    for i, cor in enumerate(padrao):
        lin, col = divmod(i, 2)
        bayer[lin::2, col::2] = rgb_lin[lin::2, col::2, "RGB".index(cor)]
    return bayer


def raw_sintetico(padrao, preto=12.0, ruido=1.5, semente=0):
    """imagem -> linear -> dominante de cor -> mosaico -> nível de preto + ruído."""
    lin = cena_sintetica() ** 2.2
    lin = lin * np.array([0.55, 1.0, 0.75], np.float32) * 0.9  # sensor "esverdeado"
    bayer = mosaico(lin, padrao)
    rng = np.random.default_rng(semente)
    raw = preto + bayer * (255.0 - preto) + rng.normal(0, ruido, bayer.shape)
    return np.clip(np.round(raw), 0, 255).astype(np.uint8)


# ---------------------------------------------------------------- comparação

def le_info(caminho):
    info = {}
    with open(caminho, encoding="utf-8") as f:
        for linha in f:
            k, v = linha.strip().split("=", 1)
            info[k] = np.array([float(x) for x in v.split(",")])
    return info


def psnr(a, b):
    mse = np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2)
    return float("inf") if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)


def confere_equalizacao(prefixo, h, w, etapas_py, info_c):
    """A equalização é uma LUT com degraus: ±1 no nível de entrada pode pular vários
    níveis na saída (como no gama). Então confere as peças separadamente: a curva,
    o nível de entrada da curva e se o C aplicou a própria curva ao próprio nível."""
    _, curva_py = isp.equalizacao_histograma(etapas_py["wb"])
    curva_c = info_c["curva_equalizacao"] / 65535.0
    dif_curva = np.abs(curva_c - curva_py).max() * 255
    wb_c = np.fromfile(f"{prefixo}_wb.rgb16", np.uint16).reshape(h, w, 3).astype(np.uint32)
    idx_c = (wb_c * 255 + 32767) // 65535  # mesma conta de isp_equalizacao_histograma
    idx_py = np.round(np.clip(etapas_py["wb"], 0, 1) * 255).astype(np.uint32)
    dif_idx = np.abs(idx_c.astype(int) - idx_py.astype(int))
    eq_c = np.fromfile(f"{prefixo}_contraste.rgb16", np.uint16).reshape(h, w, 3)
    aplicada = np.array_equal(eq_c, info_c["curva_equalizacao"].astype(np.uint16)[idx_c])
    print(f"  curva equalização  dif. máx = {dif_curva:.4f} níveis")
    print(f"  entrada da curva   dif. máx = {dif_idx.max()}   amostras diferentes: "
          f"{np.mean(dif_idx > 0) * 100:.3f} %")
    print(f"  curva aplicada     {'certo' if aplicada else 'ERRADO'}")
    return dif_curva <= TOL_LINEAR and dif_idx.max() <= TOL_INDICE and aplicada


def roda_caso(raw, padrao, wb, gama=isp.GAMA_PADRAO, nivel_preto=None, contraste="esticamento",
              nome="caso"):
    h, w = raw.shape
    entrada = os.path.join(PASTA_SAIDA, f"{nome}.raw")
    raw.tofile(entrada)
    prefixo = os.path.join(PASTA_SAIDA, nome)
    preto_arg = "-1" if nivel_preto is None else str(nivel_preto)
    subprocess.run([EXE, entrada, str(w), str(h), padrao, wb, str(gama), preto_arg, prefixo,
                    contraste], check=True, creationflags=SEM_JANELA)

    final_py, etapas_py, info_py = isp.pipeline(raw, padrao=padrao, nivel_preto=nivel_preto,
                                                wb=wb, gama=gama, contraste=contraste)
    info_c = le_info(prefixo + "_info.txt")
    ok = True
    print(f"\n=== {nome}: {w}x{h} {padrao} {wb} {contraste} gama={gama}")

    # estatísticas
    linhas = [
        ("nível de preto", np.atleast_1d(info_py["nivel_preto"]), info_c["nivel_preto"]),
        ("ganhos WB", np.asarray(info_py["ganhos_wb"]), info_c["ganhos_wb"]),
        ("limites contraste", np.asarray(info_py["limites_contraste"]),
         info_c["limites_contraste"]),
    ]
    for rotulo, py, c in linhas:
        dif = np.max(np.abs(py - c) / np.maximum(np.abs(py), 1e-6))
        print(f"  {rotulo:18s} py={np.round(py, 4)}  c={np.round(c, 4)}  dif.rel={dif:.1e}")
        ok &= dif < 1e-3
    lut_iguais = np.array_equal(isp.gama_lut(gama), info_c["lut_gama"].astype(np.uint8))
    print(f"  LUT de gama        {'idêntica' if lut_iguais else 'DIFERENTE'}")
    ok &= lut_iguais

    # etapas lineares (float [0,1] no Python, uint16 0..65535 no C)
    lineares = ["demosaico", "gama", "wb"] + (["contraste"] if contraste == "esticamento" else [])
    for etapa in lineares:
        c = np.fromfile(f"{prefixo}_{etapa}.rgb16", np.uint16).reshape(h, w, 3)
        dif = np.abs(c / 65535.0 - etapas_py[etapa]) * 255
        print(f"  {etapa:18s} dif. máx = {dif.max():.4f} níveis   média = {dif.mean():.5f}")
        ok &= dif.max() <= TOL_LINEAR
    if contraste == "equalizacao":
        ok &= confere_equalizacao(prefixo, h, w, etapas_py, info_c)

    # A gama já foi aplicada antes do WB. A saída apenas quantiza o contraste para 8 bits.
    c16 = np.fromfile(f"{prefixo}_contraste.rgb16", np.uint16).reshape(h, w, 3)
    saida_c = ((c16.astype(np.uint32) * 255 + 32767) // 65535).astype(np.uint8)
    c = np.fromfile(prefixo + "_final.rgb888", np.uint8).reshape(h, w, 3)
    dif = np.abs(c.astype(int) - final_py.astype(int))
    p = psnr(c, final_py)
    conversao_certa = np.array_equal(c, saida_c)
    print(f"  final (8 bits)     dif. máx = {dif.max()}   amostras > 1: "
          f"{np.mean(dif > 1) * 100:.4f} %   PSNR = {p:.1f} dB")
    ok &= conversao_certa and p >= (PSNR_MIN if contraste == "esticamento" else PSNR_MIN_EQ)

    t = info_c["tempos_ms"]
    print(f"  tempos no PC (ms): preto {t[0]:.1f} | demosaico {t[1]:.1f} | gama {t[4]:.1f} | "
          f"WB {t[2]:.1f} | contraste {t[3]:.1f}")
    print("  ->", "OK" if ok else "FALHOU")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", help="arquivo .raw da placa (senão usa um RAW sintético)")
    ap.add_argument("--largura", type=int)
    ap.add_argument("--altura", type=int)
    ap.add_argument("--padrao", default=None, choices=isp.PADROES,
                    help="com --raw: padrão do mosaico (padrão: testa BGGR)")
    ap.add_argument("--cc", help='compilador, ex.: --cc "gcc" ou --cc "zig cc"')
    args = ap.parse_args()

    compila(args.cc)
    resultados = []
    if args.raw:
        w, h = args.largura, args.altura
        txt = os.path.splitext(args.raw)[0] + ".txt"
        if (w is None or h is None) and os.path.exists(txt):
            meta = isp.le_meta(txt)
            w, h = int(meta["largura"]), int(meta["altura"])
        if w is None or h is None:
            ap.error("informe --largura e --altura (ou deixe o .txt ao lado do .raw)")
        raw = isp.le_raw(args.raw, w, h)
        nome = os.path.splitext(os.path.basename(args.raw))[0]
        for wb in ("grayworld", "whitepatch"):
            for contraste in ("esticamento", "equalizacao"):
                resultados.append(roda_caso(raw, args.padrao or "BGGR", wb, contraste=contraste,
                                            nome=f"{nome}_{wb}_{contraste}"))
    else:
        for padrao in isp.PADROES:
            raw = raw_sintetico(padrao)
            for wb in ("grayworld", "whitepatch"):
                resultados.append(roda_caso(raw, padrao, wb, nome=f"sint_{padrao}_{wb}"))
        # nível de preto fixo e outro gama (o 2,2 de antes), para exercitar os outros caminhos
        resultados.append(roda_caso(raw_sintetico("BGGR"), "BGGR", "grayworld", gama=2.2,
                                    nivel_preto=10.0, nome="sint_preto_fixo"))
        # equalização de histograma no lugar do esticamento
        for wb in ("grayworld", "whitepatch"):
            resultados.append(roda_caso(raw_sintetico("BGGR"), "BGGR", wb,
                                        contraste="equalizacao", nome=f"sint_equalizacao_{wb}"))

    total = len(resultados)
    print(f"\n{sum(resultados)}/{total} casos OK")
    sys.exit(0 if all(resultados) else 1)


if __name__ == "__main__":
    main()
