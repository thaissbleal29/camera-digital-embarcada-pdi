"""placa.py — compila, grava e conversa com a placa pelo USB-C (sem ST-Link).

Uso:
    python ferramentas/placa.py compila     # build do projeto no CubeIDE (sem abrir a janela)
    python ferramentas/placa.py grava       # grava o .bin por DFU
    python ferramentas/placa.py monitor     # mostra o printf da placa; o que você digitar é enviado
    python ferramentas/placa.py monitor --tela  # idem + recebe a tela (usado pela interface.py)
    python ferramentas/placa.py foto        # pede uma captura RAW e salva cena_XX.raw/.txt
    python ferramentas/placa.py foto --isp  # pede a imagem já processada e salva PNG
    python ferramentas/placa.py tudo        # compila + grava + monitor

Gravação: se a placa já roda um firmware nosso com usb_link (firmware/usb), o script manda
"BOOT" pela porta COM e ela entra sozinha no modo DFU. Senão, ele pede para segurar BOOT e
apertar RESET, e espera a placa aparecer.

Configuração: ajuste as constantes abaixo ou use as opções (--workspace, --projeto, ...).
O build pela linha de comando exige o CubeIDE FECHADO (o workspace fica travado).

Precisa de: pyserial (pip install pyserial), numpy e matplotlib (só para salvar PNG).
"""

import argparse
import base64
import glob
import os
import re
import struct
import subprocess
import sys
import threading
import time
import zlib

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# ---------------------------------------------------------------- configuração
WORKSPACE = os.path.join(RAIZ, "stm32cubeide")  # workspace do CubeIDE, dentro do repositório
PROJETO = "testes_h743_certo"  # nome do projeto no workspace (STM32H743VITx)
CONFIG = "Debug"           # configuração de build
ENDERECO = "0x08000000"

CUBEIDE = glob.glob(r"C:\ST\STM32CubeIDE_*\STM32CubeIDE\stm32cubeidec.exe")
PROGRAMMER = [r"C:\Program Files\STMicroelectronics\STM32Cube\STM32CubeProgrammer\bin"
              r"\STM32_Programmer_CLI.exe"] + glob.glob(
    r"C:\ST\STM32CubeIDE_*\STM32CubeIDE\plugins\*cubeprogrammer*\tools\bin"
    r"\STM32_Programmer_CLI.exe")

# No Windows, não abre uma janela de console para cada programa chamado
# (gcc, STM32_Programmer_CLI, CubeIDE): importante quando roda pela interface.
SEM_JANELA = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

VID_ST, PID_CDC = 0x0483, 0x5740  # VID/PID padrão do USB CDC gerado pelo CubeMX
MAGICO = b"@@IMG"  # foto
MAGICO_TELA = b"@@TLA"  # framebuffer da tela (tela simulada no PC)
MAGICOS = {MAGICO: "imagem", MAGICO_TELA: "tela"}  # mesmo tamanho e mesmo cabeçalho
CABECALHO = struct.Struct("<HHBII")  # w, h, fmt, n, crc32 (ver usb_link.h)
FMT_BAYER8, FMT_RGB16, FMT_RGB888, FMT_RGB565 = range(4)  # isp_fmt_t


def primeiro_existente(caminhos, nome):
    for c in caminhos:
        if os.path.exists(c):
            return c
    sys.exit(f"Não achei o {nome}. Ajuste o caminho no começo de placa.py.")


# ---------------------------------------------------------------- compilação

def compila(args):
    ide = primeiro_existente(CUBEIDE, "stm32cubeidec.exe (STM32CubeIDE)")
    cmd = [ide, "--launcher.suppressErrors", "-nosplash",
           "-application", "org.eclipse.cdt.managedbuilder.core.headlessbuild",
           "-data", args.workspace, "-build", f"{args.projeto}/{args.config}"]
    print("Compilando", args.projeto, "...")
    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                       creationflags=SEM_JANELA)
    saida = r.stdout + r.stderr
    for linha in saida.splitlines():  # só o que interessa: erros, avisos e tamanho
        if re.search(r"error|warning|text\s+data\s+bss|^\s*\d+\s+\d+\s+\d+", linha, re.I):
            print("  " + linha)
    if r.returncode != 0 or re.search(r"\berror\b", saida) or "Build Failed" in saida:
        if "workspace" in saida.lower() and "in use" in saida.lower():
            print("O workspace está em uso: feche o CubeIDE e tente de novo.")
        sys.exit("Falha na compilação.")
    print("Compilado:", caminho_bin(args))


def caminho_bin(args):
    return os.path.join(args.workspace, args.projeto, args.config, args.projeto + ".bin")


def caminho_ascii_windows(caminho):
    """Forma curta 8.3, usada porque o CubeProgrammer rejeita caminhos com acentos."""
    if os.name != "nt":
        return caminho
    import ctypes
    tamanho = ctypes.windll.kernel32.GetShortPathNameW(caminho, None, 0)
    if not tamanho:
        return caminho
    buffer = ctypes.create_unicode_buffer(tamanho)
    if not ctypes.windll.kernel32.GetShortPathNameW(caminho, buffer, tamanho):
        return caminho
    return buffer.value


# ---------------------------------------------------------------- gravação (DFU)

def programmer(*params, mostrar=False):
    cli = primeiro_existente(PROGRAMMER, "STM32_Programmer_CLI.exe")
    r = subprocess.run([cli, *params], capture_output=True, text=True, errors="replace",
                       creationflags=SEM_JANELA)
    if mostrar:
        print(r.stdout)
    return r


def porta_dfu():
    """Devolve 'USB1' (etc.) se houver uma placa em modo DFU, senão None."""
    m = re.search(r"Device Index\s*:\s*(USB\d+)", programmer("-l", "usb").stdout)
    return m.group(1) if m else None


def espera_dfu(segundos):
    fim = time.time() + segundos
    while time.time() < fim:
        p = porta_dfu()
        if p:
            return p
        time.sleep(0.5)
    return None


def grava(args):
    binario = caminho_bin(args)
    if not os.path.exists(binario):
        sys.exit(f"{binario} não existe. Rode 'compila' antes (ou confira --workspace/--projeto).")

    dfu = porta_dfu()
    if not dfu:
        porta = acha_porta(args.porta, espera=0)
        if porta:
            print(f"Pedindo para a placa entrar em DFU pela {porta} ...")
            try:
                with abre_serial(porta) as s:
                    s.write(b"BOOT\n")
            except Exception:
                pass  # a placa reinicia e a porta some no meio: é esperado
            dfu = espera_dfu(8)
    if not dfu:
        print("Coloque a placa em modo DFU: segure BOOT, aperte e solte RESET, solte BOOT.")
        dfu = espera_dfu(60)
        if not dfu:
            sys.exit("Nenhuma placa em DFU apareceu em 60 s.")

    print(f"Gravando {os.path.basename(binario)} em {dfu} ...")
    r = programmer("-c", f"port={dfu}", "-w", caminho_ascii_windows(binario),
                   ENDERECO, "-v", "-s")
    if "File download complete" not in r.stdout or "verified successfully" not in r.stdout:
        print(r.stdout[-2000:])
        sys.exit("Falha na gravação.")
    print("Gravado e verificado. Firmware iniciado.")


# ---------------------------------------------------------------- porta COM

def serial_mod():
    try:
        import serial
        import serial.tools.list_ports
        return serial
    except ImportError:
        sys.exit("Falta o pyserial: pip install pyserial")


def acha_porta(porta, espera=10.0):
    """Porta COM da placa (pelo VID/PID do CDC). Espera ela aparecer por até 'espera' s."""
    if porta:
        return porta
    serial = serial_mod()
    fim = time.time() + espera
    while True:
        for p in serial.tools.list_ports.comports():
            if p.vid == VID_ST and p.pid == PID_CDC:
                return p.device
        if time.time() >= fim:
            return None
        time.sleep(0.3)


def abre_serial(porta):
    serial = serial_mod()
    try:
        return serial.Serial(porta, 115200, timeout=0.1)  # baud é ignorado no USB CDC
    except serial.SerialException as e:
        if "Acesso negado" in str(e) or "Access is denied" in str(e) or "PermissionError" in str(e):
            sys.exit(f"A porta {porta} já está aberta em outro programa (outra janela da "
                     "interface, PuTTY, monitor do VS Code...). Feche-o e tente de novo.")
        sys.exit(f"Não consegui abrir a porta {porta}: {e}")


class Leitor:
    """Separa o texto (printf) dos quadros binários ("@@IMG" fotos, "@@TLA" tela) que
    chegam misturados."""

    def __init__(self, ser):
        self.ser = ser
        self.buf = b""

    def proximo(self, timeout=None):
        """Devolve ('texto', str), ('imagem', dict), ('tela', dict) ou None se der timeout."""
        fim = None if timeout is None else time.time() + timeout
        while True:
            achados = [j for j in (self.buf.find(m) for m in MAGICOS) if j >= 0]
            i = min(achados) if achados else -1
            if i > 0:  # texto antes de um quadro
                texto, self.buf = self.buf[:i], self.buf[i:]
                return "texto", texto.decode("utf-8", "replace").replace("\r", "")  # o \r\n da placa vira \n
            if i == 0:
                item = self._quadro(fim)
                if item is not None:
                    return item
            else:
                # devolve o texto, mas guarda o final se ele puder ser o começo de um quadro
                guarda = next((k for k in range(len(MAGICO) - 1, 0, -1)
                               if any(self.buf.endswith(m[:k]) for m in MAGICOS)), 0)
                corte = len(self.buf) - guarda
                if corte > 0:
                    texto, self.buf = self.buf[:corte], self.buf[corte:]
                    return "texto", texto.decode("utf-8", "replace").replace("\r", "")  # o \r\n da placa vira \n
            if fim is not None and time.time() > fim:
                return None
            self.buf += self.ser.read(4096)

    def _quadro(self, fim):
        """Lê um quadro. Devolve ('imagem' ou 'tela', dict), ('texto', aviso) se a imagem
        veio incompleta, ou None (timeout de quem chamou / cabeçalho inválido)."""
        tipo = MAGICOS[self.buf[:len(MAGICO)]]
        tam_cab = len(MAGICO) + CABECALHO.size
        while len(self.buf) < tam_cab:
            if fim is not None and time.time() > fim:
                return None
            self.buf += self.ser.read(4096)
        w, h, fmt, n, crc = CABECALHO.unpack(self.buf[len(MAGICO):tam_cab])
        bytes_px = {FMT_BAYER8: 1, FMT_RGB16: 6, FMT_RGB888: 3, FMT_RGB565: 2}.get(fmt)
        if bytes_px is None or n != w * h * bytes_px:
            self.buf = self.buf[len(MAGICO):]  # cabeçalho inválido: descarta e segue
            return None
        # Prazo para a imagem inteira chegar. Sem ele, um pedaço perdido no caminho
        # faria o monitor esperar para sempre e engolir o texto seguinte como pixels.
        prazo = time.time() + 3.0 + n / 50_000
        while len(self.buf) < tam_cab + n:
            if time.time() > prazo:
                recebido = len(self.buf) - tam_cab
                self.buf = b""  # o que chegou depois está misturado aos pixels: descarta
                return ("texto", f"[aviso: imagem {w}x{h} incompleta, chegaram {recebido} de "
                                 f"{n} bytes; descartada]\n")
            self.buf += self.ser.read(65536)
        dados, self.buf = self.buf[tam_cab:tam_cab + n], self.buf[tam_cab + n:]
        crc_ok = zlib.crc32(dados) == crc
        if not crc_ok:
            # Quadro cortado (a placa desistiu no meio: o PC ficou > 2 s sem ler)? Então o
            # próximo quadro começou dentro destes "pixels": devolve-o ao buffer para não
            # perder o sincronismo (senão os pixels seguintes viram lixo no console).
            achados = [j for j in (dados.find(m) for m in MAGICOS) if j >= 0]
            if achados:
                j = min(achados)
                self.buf = dados[j:] + self.buf
                return ("texto", f"[aviso: quadro {w}x{h} cortado ({j} de {n} bytes); "
                                 "descartado]\n")
        return (tipo, {"w": w, "h": h, "fmt": fmt, "dados": dados, "crc_ok": crc_ok})


# ---------------------------------------------------------------- salvar imagens

def proximo_nome(pasta):
    os.makedirs(pasta, exist_ok=True)
    i = 0
    while glob.glob(os.path.join(pasta, f"cena_{i:02d}*")):
        i += 1
    return os.path.join(pasta, f"cena_{i:02d}")


def salva_imagem(img, pasta):
    import numpy as np

    prefixo = proximo_nome(pasta)
    w, h, fmt, dados = img["w"], img["h"], img["fmt"], img["dados"]
    if not img["crc_ok"]:
        print("  aviso: CRC não confere, a imagem chegou corrompida")
    if fmt == FMT_BAYER8:
        # mesmo formato do openmv/captura_raw.py: serve para processa_raw.py e compara.py
        with open(prefixo + ".raw", "wb") as f:
            f.write(dados)
        with open(prefixo + ".txt", "w", encoding="utf-8") as f:
            f.write(f"largura={w}\naltura={h}\nformato=bayer8\nsensor=OV7725\n")
        print(f"  salvo {prefixo}.raw ({w}x{h} Bayer)")
        return
    if fmt == FMT_RGB16:
        with open(prefixo + ".rgb16", "wb") as f:
            f.write(dados)
        print(f"  salvo {prefixo}.rgb16 ({w}x{h}, uint16 x 3)")
        return
    if fmt == FMT_RGB565:
        v = np.frombuffer(dados, "<u2").reshape(h, w).astype(np.uint32)
        r, g, b = (v >> 11) & 31, (v >> 5) & 63, v & 31
        rgb = np.stack([r * 255 // 31, g * 255 // 63, b * 255 // 31], axis=2).astype(np.uint8)
    else:  # RGB888
        rgb = np.frombuffer(dados, np.uint8).reshape(h, w, 3)
    import matplotlib.image  # leve (sem pyplot); o monitor já o carrega ao abrir
    matplotlib.image.imsave(prefixo + ".png", rgb)
    print(f"  salvo {prefixo}.png ({w}x{h})")


# ---------------------------------------------------------------- comandos

def monitor(args):
    """Mostra o texto da placa, salva as fotos e repassa o teclado. Com --tela, pede o
    framebuffer ("TELA" a cada segundo) e imprime cada quadro numa linha
    "@@TELA <w> <h> <base64 do zlib dos pixels RGB565>", que a interface.py desenha."""
    porta = acha_porta(args.porta)
    if not porta:
        sys.exit("A porta COM da placa não apareceu (firmware com USB CDC está rodando?).")
    print(f"Monitor em {porta}. Comandos: BOOT, PING, FOTO, FOTOISP, LISTA, SLOT n; "
          "botões: K1, ESQ, DIR, OK. Ctrl+C sai.")
    import matplotlib.image  # noqa: F401  carrega já, para não pausar a leitura na 1ª foto
    import numpy  # noqa: F401
    with abre_serial(porta) as ser:
        trava = threading.Lock()  # duas threads escrevem na porta

        def escreve(texto):
            with trava:
                ser.write(texto.encode() + b"\n")

        def teclado():
            for linha in sys.stdin:
                escreve(linha.strip())

        def batimento():  # sem isto a placa para de mandar a tela em 3 s
            while True:
                escreve("TELA")
                time.sleep(1.0)

        threading.Thread(target=teclado, daemon=True).start()
        if args.tela:
            threading.Thread(target=batimento, daemon=True).start()
        leitor = Leitor(ser)
        meio_de_linha = False  # o último texto não terminou em \n
        try:
            while True:
                item = leitor.proximo()
                if item[0] == "texto":
                    print(item[1], end="", flush=True)
                    meio_de_linha = not item[1].endswith("\n")
                elif item[0] == "tela":
                    v = item[1]
                    if args.tela and v["crc_ok"]:
                        dados = base64.b64encode(zlib.compress(v["dados"], 1)).decode()
                        quebra = "\n" if meio_de_linha else ""  # a tela vai numa linha só dela
                        print(f"{quebra}@@TELA {v['w']} {v['h']} {dados}", flush=True)
                        meio_de_linha = False
                else:
                    salva_imagem(item[1], args.pasta)
        except KeyboardInterrupt:
            print()
        except Exception as e:  # placa reiniciou / cabo tirado
            print(f"\nConexão perdida: {e}")


def foto(args):
    porta = acha_porta(args.porta)
    if not porta:
        sys.exit("A porta COM da placa não apareceu.")
    with abre_serial(porta) as ser:
        ser.reset_input_buffer()
        ser.write(b"FOTOISP\n" if args.isp else b"FOTO\n")
        leitor = Leitor(ser)
        fim = time.time() + 10
        while time.time() < fim:
            item = leitor.proximo(timeout=fim - time.time())
            if item is None:
                break
            if item[0] == "texto":
                print(item[1], end="", flush=True)
            elif item[0] == "imagem":
                salva_imagem(item[1], args.pasta)
                return
    sys.exit("A placa não mandou imagem em 10 s (o firmware trata USB_CMD_FOTO_*?).")


def tudo(args):
    compila(args)
    grava(args)
    monitor(args)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("comando", choices=("compila", "grava", "monitor", "foto", "tudo"))
    ap.add_argument("--workspace", default=WORKSPACE)
    ap.add_argument("--projeto", default=PROJETO)
    ap.add_argument("--config", default=CONFIG)
    ap.add_argument("--porta", help="ex.: COM5 (padrão: acha pelo VID/PID)")
    ap.add_argument("--pasta", default=os.path.join(RAIZ, "capturas"),
                    help="onde salvar as imagens recebidas")
    ap.add_argument("--isp", action="store_true", help="foto: pede a imagem já processada")
    ap.add_argument("--tela", action="store_true",
                    help="monitor: pede a tela da câmera e imprime os quadros (interface.py)")
    args = ap.parse_args()
    {"compila": compila, "grava": grava, "monitor": monitor, "foto": foto,
     "tudo": tudo}[args.comando](args)


if __name__ == "__main__":
    main()
