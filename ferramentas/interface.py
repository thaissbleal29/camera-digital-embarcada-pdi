"""interface.py — interface gráfica do projeto (PyQt6, tema escuro).

    py ferramentas/interface.py      (ou dois cliques em interface.bat)

Aba "ISP no PC": abre um .raw (ou gera um sintético), roda o ISP de referência
(pc/isp.py) e, se marcado, o ISP em C (firmware/isp) no mesmo RAW. Mostra as etapas
com histogramas, os parâmetros calculados e a diferença C x Python.

Aba "Placa": compilar, gravar (DFU), monitor serial e fotos. Por baixo roda
ferramentas/placa.py com QProcess, sem abrir janelas de console.

Aba "Câmera": a tela da câmera simulada no PC. A placa manda o framebuffer (o mesmo
que vai para a LCD) pelo USB, e os botões daqui (K1, e o encoder com botão que ainda
não temos) vão para a placa como comandos K1/ESQ/DIR/OK.

Precisa de: PyQt6, numpy, matplotlib, pyserial (aba Placa) e gcc (comparação com o C).
"""

import base64
import glob
import os
import re
import subprocess
import sys
import threading
import time
import zlib

import matplotlib
import cv2
import numpy as np

matplotlib.use("QtAgg")
import matplotlib.image  # noqa: E402
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402
from PyQt6.QtCore import (QObject, QProcess, QProcessEnvironment, QRect, Qt,  # noqa: E402
                          QTimer, QUrl)
from PyQt6.QtCore import pyqtSignal  # noqa: E402
from PyQt6.QtGui import (QColor, QDesktopServices, QFont, QImage, QKeySequence,  # noqa: E402
                         QPainter, QPalette, QShortcut, QTextCharFormat, QTextCursor)
from PyQt6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDial,  # noqa: E402
                             QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGroupBox,
                             QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMainWindow,
                             QMessageBox, QPlainTextEdit, QPushButton, QScrollArea,
                             QSpinBox, QTabWidget, QVBoxLayout, QWidget)

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
for sub in ("pc", os.path.join("firmware", "isp", "teste"), "ferramentas"):
    sys.path.insert(0, os.path.join(RAIZ, sub))
import compara  # noqa: E402  (firmware/isp/teste/compara.py: compila e roda o C)
import isp  # noqa: E402  (pc/isp.py: a referência)
import placa  # noqa: E402  (ferramentas/placa.py)

PLACA_PY = os.path.join(RAIZ, "ferramentas", "placa.py")
CAPTURAS = os.path.join(RAIZ, "capturas")
SEM_JANELA = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

# ---------------------------------------------------------------- cores (tema escuro)
FUNDO = "#1e1f22"
PAINEL = "#2b2d31"
CAMPO = "#232428"
BORDA = "#3c3f45"
TEXTO = "#e3e3e3"
APAGADO = "#8b9099"
DESTAQUE = "#4c8bf5"
CONSOLE = "#151618"
VERDE = "#4ec9b0"
VERMELHO = "#f48771"
AMARELO = "#dcdcaa"

matplotlib.rcParams.update({
    "figure.facecolor": FUNDO, "axes.facecolor": CAMPO, "savefig.facecolor": FUNDO,
    "axes.edgecolor": BORDA, "text.color": TEXTO, "axes.labelcolor": TEXTO,
    "xtick.color": APAGADO, "ytick.color": APAGADO, "axes.titlecolor": TEXTO,
})

ESTILO = f"""
QWidget {{ font-size: 10pt; }}
QGroupBox {{ border: 1px solid {BORDA}; border-radius: 6px; margin-top: 12px;
             padding: 8px 6px 6px 6px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 8px; padding: 0 4px; color: {APAGADO}; }}
QPushButton {{ background: {PAINEL}; border: 1px solid {BORDA}; border-radius: 5px;
               padding: 5px 10px; }}
QPushButton:hover {{ border-color: {DESTAQUE}; }}
QPushButton:pressed {{ background: {BORDA}; }}
QPushButton:disabled {{ color: {APAGADO}; }}
QPushButton#principal {{ background: {DESTAQUE}; border-color: {DESTAQUE}; color: white;
                         font-weight: bold; }}
QPushButton#principal:disabled {{ background: {BORDA}; border-color: {BORDA}; }}
QLineEdit, QComboBox, QDoubleSpinBox {{ background: {CAMPO}; border: 1px solid {BORDA};
               border-radius: 4px; padding: 3px 5px; }}
QPlainTextEdit {{ background: {CAMPO}; border: 1px solid {BORDA}; border-radius: 4px; }}
QPlainTextEdit#console {{ background: {CONSOLE}; }}
QTabWidget::pane {{ border: none; }}
QTabBar::tab {{ background: {FUNDO}; padding: 7px 18px; border: none; color: {APAGADO}; }}
QTabBar::tab:selected {{ color: {TEXTO}; border-bottom: 2px solid {DESTAQUE}; }}
QStatusBar {{ color: {APAGADO}; }}
QLabel#dica {{ color: {APAGADO}; font-size: 8pt; }}
"""


def aplica_tema(app):
    app.setStyle("Fusion")
    p = QPalette()
    for papel, cor in [
        (QPalette.ColorRole.Window, FUNDO), (QPalette.ColorRole.WindowText, TEXTO),
        (QPalette.ColorRole.Base, CAMPO), (QPalette.ColorRole.AlternateBase, PAINEL),
        (QPalette.ColorRole.Text, TEXTO), (QPalette.ColorRole.Button, PAINEL),
        (QPalette.ColorRole.ButtonText, TEXTO), (QPalette.ColorRole.Highlight, DESTAQUE),
        (QPalette.ColorRole.HighlightedText, "#ffffff"), (QPalette.ColorRole.ToolTipBase, PAINEL),
        (QPalette.ColorRole.ToolTipText, TEXTO), (QPalette.ColorRole.PlaceholderText, APAGADO),
    ]:
        p.setColor(papel, QColor(cor))
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(APAGADO))
    p.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(APAGADO))
    app.setPalette(p)
    app.setStyleSheet(ESTILO)


# ---------------------------------------------------------------- utilidades

def para_8bits(rgb):
    return np.round(np.clip(rgb, 0, 1) * 255).astype(np.uint8)


def psnr(a, b):
    mse = np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2)
    return float("inf") if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)


def desenha_histograma(ax, img):
    if img.ndim == 2:
        hist = np.bincount(img.ravel(), minlength=256)
        niveis = np.flatnonzero(hist)
        if len(niveis) <= 2:
            # Imagens binárias concentram tudo em 0 e 255. Barras e uma pequena
            # margem impedem que os picos desapareçam sob as bordas do gráfico.
            ax.bar(niveis, hist[niveis], width=4, color=TEXTO, align="center")
            ax.set_xticks(niveis)
            ax.set_xlim(-5, 260)
        else:
            ax.plot(hist, color=TEXTO, lw=0.7)
            ax.set_xlim(0, 255)
    else:
        for c, cor in enumerate(("#ff6b6b", "#51cf66", "#4dabf7")):
            ax.plot(np.bincount(img[..., c].ravel(), minlength=256), color=cor, lw=0.7)
        ax.set_xlim(0, 255)
    ax.set_yticks([])
    ax.tick_params(labelsize=7)


def caixa(titulo, *widgets):
    g = QGroupBox(titulo)
    lay = QVBoxLayout(g)
    lay.setSpacing(5)
    for w in widgets:
        lay.addWidget(w)
    return g


def dica(texto):
    r = QLabel(texto)
    r.setObjectName("dica")
    r.setWordWrap(True)
    return r


def botao(texto, acao, principal=False):
    b = QPushButton(texto)
    b.clicked.connect(acao)
    if principal:
        b.setObjectName("principal")
    return b


def fonte_mono(tamanho=9):
    f = QFont("Consolas", tamanho)
    f.setStyleHint(QFont.StyleHint.Monospace)
    return f


def painel_rolavel(conteudo, largura):
    """Mantém painéis laterais utilizáveis em monitores de pouca altura (ex.: 768p)."""
    rolagem = QScrollArea()
    rolagem.setWidget(conteudo)
    rolagem.setWidgetResizable(True)
    rolagem.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    rolagem.setFrameShape(QFrame.Shape.NoFrame)
    rolagem.setFixedWidth(largura)
    return rolagem


class Sinal(QObject):
    """Leva resultados da thread de trabalho para a thread da janela."""
    pronto = pyqtSignal(object)


class DemonstracaoEducativa(QDialog):
    """Percorre o pipeline mostrando, para cada etapa, imagem, histograma e explicação."""

    EXPLICACOES = {
        "RAW cru": "Mosaico Bayer original: cada pixel mede apenas vermelho, verde ou azul.",
        "Demosaico": "Reconstrói os três canais RGB por interpolação dos pixels vizinhos.",
        "Gama": "Redistribui principalmente os tons médios por meio de uma tabela de consulta.",
        "Balanço de branco": "Ajusta os ganhos de R, G e B para corrigir a dominante de cor.",
        "Contraste": "Espalha as intensidades pelo intervalo disponível, realçando diferenças.",
        "Resultado final": "Imagem resultante depois de todas as etapas do ISP.",
    }

    def __init__(self, nome, etapas, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Visão específica — {nome}")
        self.resize(1000, 650)
        self.etapas = etapas
        self.indice = 0

        raiz = QVBoxLayout(self)
        topo = QHBoxLayout()
        self.etapa = QComboBox()
        self.etapa.addItems([nome for nome, _ in etapas])
        self.etapa.currentIndexChanged.connect(self._seleciona)
        self.filtro = QComboBox()
        self.filtro.addItems(["Original", "Escala de cinza", "Limiarização",
                              "Suavização", "Detecção de bordas"])
        self.filtro.currentIndexChanged.connect(self._desenha)
        topo.addWidget(QLabel("Etapa do pipeline"))
        topo.addWidget(self.etapa, 1)
        topo.addWidget(QLabel("Visualização/filtro"))
        topo.addWidget(self.filtro, 1)
        raiz.addLayout(topo)

        self.explicacao = dica("")
        raiz.addWidget(self.explicacao)
        self.figura = Figure(figsize=(9, 5), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figura)
        raiz.addWidget(self.canvas, 1)
        self.metricas = QLabel()
        raiz.addWidget(self.metricas)

        botoes = QHBoxLayout()
        self.anterior = botao("← Etapa anterior", lambda: self._move(-1))
        self.proxima = botao("Próxima etapa →", lambda: self._move(1), principal=True)
        botoes.addWidget(self.anterior)
        botoes.addStretch(1)
        botoes.addWidget(self.proxima)
        raiz.addLayout(botoes)
        self._desenha()

    @staticmethod
    def _cinza(img):
        if img.ndim == 2:
            return img
        return cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)

    def _filtra(self, img):
        filtro = self.filtro.currentText()
        if filtro == "Escala de cinza":
            return self._cinza(img)
        if filtro == "Limiarização":
            cinza = self._cinza(img)
            limiar, saida = cv2.threshold(cinza, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            self._limiar = limiar
            return saida
        if filtro == "Suavização":
            return cv2.GaussianBlur(img, (5, 5), 0)
        if filtro == "Detecção de bordas":
            return cv2.Canny(self._cinza(img), 50, 150)
        return img

    def _imagem_filtrada(self):
        return self._filtra(self.etapas[self.indice][1])

    def _seleciona(self, indice):
        self.indice = indice
        self._desenha()

    def _move(self, passo):
        self.etapa.setCurrentIndex(max(0, min(len(self.etapas) - 1, self.indice + passo)))

    def _desenha(self):
        nome, _original = self.etapas[self.indice]
        img = self._imagem_filtrada()
        self.figura.clear()
        ax_img, ax_hist = self.figura.subplots(1, 2, gridspec_kw={"width_ratios": [3, 2]})
        ax_img.imshow(img, cmap="gray" if img.ndim == 2 else None, vmin=0, vmax=255)
        ax_img.set_title(f"{nome} — {self.filtro.currentText()}")
        ax_img.axis("off")
        desenha_histograma(ax_hist, img)
        ax_hist.set_title("Histograma da imagem exibida")
        ax_hist.set_xlabel("Intensidade (0 a 255)")
        self.canvas.draw()

        desc = self.EXPLICACOES[nome]
        if self.filtro.currentText() != "Original":
            desc += " O filtro selecionado é aplicado apenas para experimentação no PC."
        self.explicacao.setText(f"Etapa {self.indice + 1} de {len(self.etapas)}: {desc}")
        lum = self._cinza(img)
        extra = (f" | limiar Otsu: {self._limiar:.0f}"
                 if self.filtro.currentText() == "Limiarização" else "")
        canais = (f" | médias R/G/B: {img.reshape(-1, 3).mean(axis=0).round(1)}"
                   if img.ndim == 3 else "")
        self.metricas.setText(f"Média: {lum.mean():.1f} | contraste (σ): {lum.std():.1f} | "
                              f"mínimo/máximo: {lum.min()}/{lum.max()}{canais}{extra}")
        self.anterior.setEnabled(self.indice > 0)
        self.proxima.setEnabled(self.indice < len(self.etapas) - 1)


class ComparacaoCPython(QDialog):
    """Compara visualmente as duas implementações executadas sobre o mesmo RAW no PC."""

    def __init__(self, nome, python_img, c_img, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Comparação C × Python — {nome}")
        self.resize(1050, 680)

        raiz = QVBoxLayout(self)
        explicacao = dica("As duas imagens foram produzidas no computador a partir do mesmo "
                          "RAW e com os mesmos parâmetros. A diferença é ampliada 20 vezes "
                          "apenas para tornar pequenas variações visíveis.")
        raiz.addWidget(explicacao)

        figura = Figure(figsize=(10, 6), layout="constrained")
        canvas = FigureCanvasQTAgg(figura)
        grade = figura.add_gridspec(2, 3, height_ratios=[3, 1])
        diferenca = np.abs(c_img.astype(np.int16) - python_img.astype(np.int16))
        diferenca_visivel = np.clip(diferenca * 20, 0, 255).astype(np.uint8)
        imagens = (("Final (Python)", python_img),
                   ("Final (C no PC)", c_img),
                   ("Diferença |C − Python| ×20", diferenca_visivel))
        for coluna, (titulo, imagem) in enumerate(imagens):
            ax = figura.add_subplot(grade[0, coluna])
            ax.imshow(imagem)
            ax.set_title(titulo)
            ax.axis("off")
            hist = figura.add_subplot(grade[1, coluna])
            desenha_histograma(hist, imagem)
        raiz.addWidget(canvas, 1)

        valor_psnr = psnr(c_img, python_img)
        diferentes = np.mean(diferenca > 1) * 100
        metricas = QLabel(f"PSNR: {valor_psnr:.1f} dB  |  diferença máxima: "
                          f"{diferenca.max()} níveis  |  amostras com diferença > 1: "
                          f"{diferentes:.3f}%")
        metricas.setAlignment(Qt.AlignmentFlag.AlignCenter)
        raiz.addWidget(metricas)


# ====================================================================== aba ISP

class AbaISP(QWidget):
    def __init__(self, janela):
        super().__init__()
        self.janela = janela
        self.raw = None
        self.nome = ""
        self.final = None
        self.etapas_educativas = None
        self.parametros_ultimos = None
        self.resultado_c = None
        self.c_compilado = False
        self.sinal = Sinal()
        self.sinal.pronto.connect(self._resultado)
        self._monta()
        self.relogio_placa = QTimer(self)
        self.relogio_placa.timeout.connect(self._atualiza_conexao_placa)
        self.relogio_placa.start(500)

    # ------------------------------------------------------------ layout
    def _monta(self):
        raiz = QHBoxLayout(self)
        lado = QVBoxLayout()

        self.rotulo_raw = dica("nenhuma imagem")
        lado.addWidget(caixa("Imagem RAW",
                             botao("Abrir .raw...", self.abre_raw),
                             botao("Gerar RAW sintético", self.gera_sintetico),
                             self.rotulo_raw))

        g = QGroupBox("ISP no PC — referência Python/C")
        form = QFormLayout(g)
        self.padrao = QComboBox()
        self.padrao.addItems(isp.PADROES)
        self.padrao.setCurrentText("BGGR")
        self.wb = QComboBox()
        self.wb.addItems(["grayworld", "whitepatch"])
        self.contraste = QComboBox()
        self.contraste.addItems(["esticamento", "equalizacao"])
        self.gama = QDoubleSpinBox()
        self.gama.setRange(0.5, 5.0)
        self.gama.setSingleStep(0.1)
        self.gama.setValue(isp.GAMA_PADRAO)
        self.preto = QLineEdit("auto")
        self.preto.setToolTip('"auto" estima pelo percentil 0,1 %; ou um número de 0 a 254')
        self.comparar_c = QCheckBox("Comparar Python × C (ambos no PC)")
        self.comparar_c.setChecked(True)
        self.comparar_c.setToolTip("Executa as implementações Python e C no computador usando "
                                  "o mesmo arquivo RAW.")
        form.addRow("Padrão Bayer", self.padrao)
        form.addRow("Balanço de branco", self.wb)
        form.addRow("Contraste", self.contraste)
        form.addRow("Gama", self.gama)
        form.addRow("Nível de preto", self.preto)
        form.addRow(self.comparar_c)
        form.addRow(dica("Estes controles processam o RAW no computador e geram os "
                         "gráficos para análise. A comparação executa Python e C sobre "
                         "o mesmo RAW no PC; não mede diretamente o STM32 e não altera o firmware."))
        lado.addWidget(g)

        self.conexao_placa = QLabel()
        self.conexao_placa.setWordWrap(True)
        self.botao_conectar_placa = botao("Conectar à placa", self._alterna_conexao_placa)
        self.isp_temp_placa = QComboBox()
        self.isp_temp_placa.addItems(["Automática", "Fria", "Neutra", "Quente"])
        self.isp_contraste_placa = QComboBox()
        self.isp_contraste_placa.addItems(["Baixo", "Médio", "Alto"])
        self.isp_contraste_placa.setCurrentIndex(1)
        self.isp_gama_placa = QComboBox()
        self.isp_gama_placa.addItems(["1,2", "1,6", "2,0"])
        self.isp_gama_placa.setCurrentIndex(1)
        hardware = QGroupBox("ISP da placa — STM32")
        hardware_form = QFormLayout(hardware)
        hardware_form.addRow(self.conexao_placa)
        hardware_form.addRow(self.botao_conectar_placa)
        hardware_form.addRow("Temperatura", self.isp_temp_placa)
        hardware_form.addRow("Contraste", self.isp_contraste_placa)
        hardware_form.addRow("Gama", self.isp_gama_placa)
        hardware_form.addRow(botao("Aplicar na placa", self._aplica_isp_placa, principal=True))
        hardware_form.addRow(dica("Processamento executado no hardware. Afeta o preview e as "
                                  "próximas fotos capturadas com ISP."))
        lado.addWidget(hardware)

        self.filtro_geral = QComboBox()
        self.filtro_geral.addItems(["Original", "Escala de cinza", "Limiarização",
                                    "Suavização", "Detecção de bordas"])
        self.filtro_geral.currentIndexChanged.connect(self._desenha_visao_geral)
        visao = QGroupBox("Filtros educativos — somente no PC")
        visao_form = QFormLayout(visao)
        visao_form.addRow("Filtro", self.filtro_geral)
        visao_form.addRow(dica("Muda apenas a visualização das seis etapas e seus histogramas; "
                               "não modifica o ISP da placa."))
        lado.addWidget(visao)

        self.botao_processar = botao("▶  Processar", self.processa, principal=True)
        self.botao_educativo = botao("Abrir visão individual", self.abre_demonstracao)
        self.botao_educativo.setEnabled(False)
        self.botao_comparacao = botao("Abrir comparação C × Python", self.abre_comparacao)
        self.botao_comparacao.setEnabled(False)
        lado.addWidget(caixa("Ações", self.botao_processar,
                             botao("Restaurar padrões", self.restaura_padroes),
                             botao("Testar os 4 padrões Bayer", self.testa_padroes),
                             botao("Salvar imagem final (PNG)...", self.salva_final)))

        self.texto_info = QPlainTextEdit()
        self.texto_info.setReadOnly(True)
        self.texto_info.setFont(fonte_mono())
        self.texto_info.setPlainText("Abra um .raw da placa ou gere um RAW sintético.")
        lado.addWidget(caixa("Resultado", self.texto_info), 1)

        lado_w = QWidget()
        lado_w.setLayout(lado)
        raiz.addWidget(painel_rolavel(lado_w, 280))

        direita = QVBoxLayout()
        acoes_visao = QHBoxLayout()
        acoes_visao.addStretch(1)
        acoes_visao.addWidget(self.botao_educativo)
        acoes_visao.addWidget(self.botao_comparacao)
        acoes_visao.addWidget(botao("Salvar visão geral", self.salva_painel))
        direita.addLayout(acoes_visao)
        self.figura = Figure(figsize=(10, 6), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figura)
        direita.addWidget(self.canvas, 1)
        raiz.addLayout(direita, 1)

    # ------------------------------------------------------------ placa
    def _placa(self):
        """A aba técnica é criada depois desta; obtém a referência sob demanda."""
        return getattr(self.janela, "aba_placa", None)

    def _atualiza_conexao_placa(self):
        placa_ui = self._placa()
        conectado = placa_ui is not None and placa_ui.monitor is not None
        vivo = conectado and placa_ui.ultimo_vivo and time.time() - placa_ui.ultimo_vivo <= 3
        if vivo:
            texto, cor = "Placa conectada e respondendo", VERDE
        elif conectado:
            texto, cor = "Conectada; aguardando resposta da placa", AMARELO
        else:
            texto, cor = "Placa desconectada", APAGADO
        self.conexao_placa.setText(f"<span style='color:{cor}'>●</span> {texto}")
        self.botao_conectar_placa.setText("Desconectar" if conectado else "Conectar à placa")

    def _alterna_conexao_placa(self):
        placa_ui = self._placa()
        if placa_ui is not None:
            placa_ui.alterna_monitor()
            self._atualiza_conexao_placa()

    def _aplica_isp_placa(self):
        placa_ui = self._placa()
        if placa_ui is None:
            return
        placa_ui.aplica_isp_placa(self.isp_temp_placa.currentIndex(),
                                  self.isp_contraste_placa.currentIndex(),
                                  self.isp_gama_placa.currentIndex())

    def restaura_padroes(self):
        """Restaura os perfis de referência do PC e do ISP embarcado."""
        self.padrao.setCurrentText("BGGR")
        self.wb.setCurrentText("grayworld")
        self.contraste.setCurrentText("esticamento")
        self.gama.setValue(isp.GAMA_PADRAO)
        self.preto.setText("auto")
        self.filtro_geral.setCurrentText("Original")
        self.isp_temp_placa.setCurrentIndex(0)
        self.isp_contraste_placa.setCurrentIndex(1)
        self.isp_gama_placa.setCurrentIndex(1)

        placa_ui = self._placa()
        if placa_ui is not None and placa_ui.monitor is not None:
            placa_ui.aplica_isp_placa(0, 1, 1)
            mensagem = "Padrões restaurados no PC e enviados para a placa."
        else:
            mensagem = "Padrões restaurados no PC; conecte a placa para aplicá-los no hardware."
        self.janela.status(mensagem)

    # ------------------------------------------------------------ entrada
    def abre_raw(self, caminho=None):
        if not caminho:
            inicio = CAPTURAS if os.path.isdir(CAPTURAS) else RAIZ
            caminho, _ = QFileDialog.getOpenFileName(self, "Abrir RAW Bayer", inicio,
                                                     "RAW Bayer 8 bits (*.raw);;Todos (*)")
        if not caminho:
            return
        txt = os.path.splitext(caminho)[0] + ".txt"
        if os.path.exists(txt):
            meta = isp.le_meta(txt)
            w, h = int(meta["largura"]), int(meta["altura"])
        else:
            tam = os.path.getsize(caminho)
            w, h = (320, 240) if tam == 320 * 240 else (640, 480) if tam == 640 * 480 else (0, 0)
            if not w:
                w, ok = QInputDialog.getInt(self, "Largura", "Largura da imagem (pixels):", 320,
                                            2, 4096)
                if not ok:
                    return
                h, ok = QInputDialog.getInt(self, "Altura", "Altura da imagem (pixels):", 240,
                                            2, 4096)
                if not ok:
                    return
        try:
            self.raw = isp.le_raw(caminho, w, h)
        except ValueError as e:
            QMessageBox.critical(self, "Erro ao abrir", str(e))
            return
        self.nome = os.path.splitext(os.path.basename(caminho))[0]
        self.rotulo_raw.setText(f"{os.path.basename(caminho)}  ·  {w}x{h}")
        self.processa()

    def gera_sintetico(self):
        self.raw = compara.raw_sintetico(self.padrao.currentText())
        self.nome = f"sintetico_{self.padrao.currentText()}"
        h, w = self.raw.shape
        self.rotulo_raw.setText(f"RAW sintético ({self.padrao.currentText()})  ·  {w}x{h}\n"
                                "preto 12, ruído σ 1,5")
        self.processa()

    def _parametros(self):
        texto = self.preto.text().strip().lower()
        if texto in ("", "auto"):
            preto = None
        else:
            preto = float(texto.replace(",", "."))
            if not 0 <= preto < 255:
                raise ValueError("nível de preto deve estar entre 0 e 254")
        return dict(padrao=self.padrao.currentText(), nivel_preto=preto,
                    wb=self.wb.currentText(), gama=float(self.gama.value()),
                    contraste=self.contraste.currentText())

    # ------------------------------------------------------------ processamento
    def processa(self):
        if self.raw is None:
            QMessageBox.information(self, "ISP", "Abra um .raw ou gere um RAW sintético primeiro.")
            return
        try:
            params = self._parametros()
        except ValueError as e:
            QMessageBox.critical(self, "Parâmetro inválido", str(e))
            return
        self.botao_processar.setEnabled(False)
        self.botao_processar.setText("Processando...")
        self.resultado_c = None
        self.botao_comparacao.setEnabled(False)
        self.janela.status("Rodando o ISP...")
        raw, comparar = self.raw, self.comparar_c.isChecked()
        threading.Thread(target=self._trabalho, args=(raw, params, comparar),
                         daemon=True).start()

    def _trabalho(self, raw, params, comparar):
        """Roda fora da thread da janela; o resultado volta pelo sinal."""
        try:
            t0 = time.perf_counter()
            final, etapas, info = isp.pipeline(raw, **params)
            t_py = time.perf_counter() - t0
            res_c = self._roda_c(raw, params) if comparar else None
            self.sinal.pronto.emit(("ok", (raw, params, final, etapas, info, t_py, res_c)))
        except Exception as e:  # mostra qualquer erro na janela em vez de sumir
            self.sinal.pronto.emit(("erro", e))

    def _roda_c(self, raw, p):
        if not self.c_compilado:
            try:
                compara.compila(None)
            except SystemExit as e:
                return {"erro": f"não compilou o C ({e})"}
            self.c_compilado = True
        h, w = raw.shape
        os.makedirs(compara.PASTA_SAIDA, exist_ok=True)
        prefixo = os.path.join(compara.PASTA_SAIDA, "interface")
        raw.tofile(prefixo + ".raw")
        preto = "-1" if p["nivel_preto"] is None else str(p["nivel_preto"])
        r = subprocess.run([compara.EXE, prefixo + ".raw", str(w), str(h), p["padrao"], p["wb"],
                            str(p["gama"]), preto, prefixo, p["contraste"]],
                           capture_output=True, text=True, creationflags=SEM_JANELA)
        if r.returncode != 0:
            return {"erro": r.stderr.strip() or "isp_cli falhou"}
        final = np.fromfile(prefixo + "_final.rgb888", np.uint8).reshape(h, w, 3)
        return {"final": final, "info": compara.le_info(prefixo + "_info.txt")}

    def _resultado(self, pacote):
        tipo, dados = pacote
        self.botao_processar.setEnabled(True)
        self.botao_processar.setText("▶  Processar")
        if tipo == "erro":
            self.janela.status("Erro no processamento")
            QMessageBox.critical(self, "Erro no ISP", str(dados))
        else:
            self._mostra(*dados)

    @staticmethod
    def _aplica_filtro_visual(img, filtro):
        if filtro == "Original":
            return img
        cinza = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        if filtro == "Escala de cinza":
            return cinza
        if filtro == "Limiarização":
            return cv2.threshold(cinza, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
        if filtro == "Suavização":
            return cv2.GaussianBlur(img, (5, 5), 0)
        return cv2.Canny(cinza, 50, 150)

    def _desenha_visao_geral(self, *_args):
        if not self.etapas_educativas:
            return
        filtro = self.filtro_geral.currentText()
        self.figura.clear()
        grade = self.figura.add_gridspec(4, 3, height_ratios=[3, 1, 3, 1])
        for j, (nome, original) in enumerate(self.etapas_educativas):
            img = self._aplica_filtro_visual(original, filtro)
            bloco, col = divmod(j, 3)
            ax_img = self.figura.add_subplot(grade[2 * bloco, col])
            ax_img.imshow(img, cmap="gray" if img.ndim == 2 else None, vmin=0, vmax=255)
            ax_img.set_title(f"{j + 1}. {nome}", fontsize=9)
            ax_img.axis("off")
            desenha_histograma(self.figura.add_subplot(grade[2 * bloco + 1, col]), img)
        p = self.parametros_ultimos
        titulo = (f"{self.nome} — {p['padrao']}, {p['wb']}, {p['contraste']}, gama "
                  f"{p['gama']:g} — visualização: {filtro}") if p else self.nome
        self.figura.suptitle(titulo, fontsize=10)
        self.canvas.draw()

    def _mostra(self, raw, p, final, etapas, info, t_py, res_c):
        self.final = final
        self.parametros_ultimos = p
        self.etapas_educativas = [
            ("RAW cru", raw.copy()),
            ("Demosaico", para_8bits(etapas["demosaico"])),
            ("Gama", para_8bits(etapas["gama"])),
            ("Balanço de branco", para_8bits(etapas["wb"])),
            ("Contraste", para_8bits(etapas["contraste"])),
            ("Resultado final", final.copy()),
        ]
        self.botao_educativo.setEnabled(True)
        c_ok = res_c is not None and "erro" not in res_c
        self.resultado_c = res_c["final"] if c_ok else None
        self.botao_comparacao.setEnabled(c_ok)
        self._desenha_visao_geral()

        g = info["ganhos_wb"]
        lo, hi = info["limites_contraste"]
        linhas = [
            f"Nível de preto: {info['nivel_preto']:.1f}",
            f"WB R/G/B: {g[0]:.2f} {g[1]:.2f} {g[2]:.2f}",
            (f"Contraste: {lo:.4f} a {hi:.4f}" if p["contraste"] == "esticamento"
             else "Contraste: equalização"),
            f"Tempo Python: {t_py * 1000:.0f} ms",
        ]
        if res_c is None:
            linhas.append("\n(comparação com C desligada)")
        elif not c_ok:
            linhas.append(f"\nC: {res_c['erro']}")
        else:
            dif = np.abs(res_c["final"].astype(int) - final.astype(int))
            pp = psnr(res_c["final"], final)
            limite = 60 if p["contraste"] == "esticamento" else 50
            linhas += [
                f"Tempo C (no PC): {res_c['info']['tempos_ms'].sum():.1f} ms",
                "",
                "C x Python, imagem final:",
                f" PSNR {pp:.1f} dB",
                f"   {'OK' if pp >= limite else 'ATENÇÃO'} (mínimo {limite} dB)",
                f" dif. máxima: {dif.max()} níveis",
                f" dif. > 1: {np.mean(dif > 1) * 100:.3f} % amostras",
            ]
        self.texto_info.setPlainText("\n".join(linhas))
        self.janela.status("Pronto")

    def abre_demonstracao(self):
        if not self.etapas_educativas:
            QMessageBox.information(self, "Demonstração", "Processe um RAW primeiro.")
            return
        DemonstracaoEducativa(self.nome, self.etapas_educativas, self).exec()

    def abre_comparacao(self):
        if self.final is None or self.resultado_c is None:
            QMessageBox.information(
                self, "Comparação C × Python",
                "Marque 'Comparar Python × C (ambos no PC)' e processe o RAW primeiro.")
            return
        ComparacaoCPython(self.nome, self.final, self.resultado_c, self).exec()

    # ------------------------------------------------------------ outras ações
    def testa_padroes(self):
        if self.raw is None:
            QMessageBox.information(self, "ISP", "Abra um .raw primeiro.")
            return
        try:
            p = self._parametros()
        except ValueError as e:
            QMessageBox.critical(self, "Parâmetro inválido", str(e))
            return
        self.janela.status("Testando os 4 padrões...")
        QApplication.processEvents()
        self.figura.clear()
        for j, padrao in enumerate(isp.PADROES):
            final, _, _ = isp.pipeline(self.raw, **{**p, "padrao": padrao})
            ax = self.figura.add_subplot(1, 4, j + 1)
            ax.imshow(final)
            ax.set_title(padrao, fontsize=11)
            ax.axis("off")
        self.figura.suptitle(f"{self.nome}: o padrão certo é o de cores naturais", fontsize=10)
        self.canvas.draw()
        self.texto_info.setPlainText("Compare as 4 versões: só uma terá cores naturais.\n\n"
                                     "Escolha esse padrão em 'Padrão Bayer' e clique em "
                                     "Processar.")
        self.janela.status("Pronto")

    def salva_final(self):
        if self.final is None:
            return
        caminho, _ = QFileDialog.getSaveFileName(self, "Salvar imagem final",
                                                 f"{self.nome}_isp.png", "PNG (*.png)")
        if caminho:
            matplotlib.image.imsave(caminho, self.final)
            self.janela.status(f"Salvo {caminho}")

    def salva_painel(self):
        caminho, _ = QFileDialog.getSaveFileName(self, "Salvar painel",
                                                 f"{self.nome}_painel.png", "PNG (*.png)")
        if caminho:
            self.figura.savefig(caminho, dpi=130)
            self.janela.status(f"Salvo {caminho}")


# ====================================================================== aba Placa

# Mensagens periódicas do firmware: viram o indicador de "placa viva", não poluem o console.
RE_VIVO = re.compile(r"^vivo (\d+)\s*$")
RE_BANNER = re.compile(r"^Camera PDI[ .-]")
RE_STATUS = re.compile(r"^status: (.*)$")
# Linhas pintadas de vermelho. "0 errors, 0 warnings" do build NÃO conta.
RE_ERRO = re.compile(r"falh|\berro\b|error:|\b[1-9]\d* errors?\b|não (consegui|achei)"
                     r"|nenhuma|não apareceu|não existe|exception|traceback")


def python_com_console():
    """O placa.py precisa de um python.exe (não pythonw), senão os programas que ele chama
    ganham janelas de console próprias. O QProcess já o roda sem janela."""
    exe = sys.executable
    if exe.lower().endswith("pythonw.exe"):
        alternativa = exe[:-len("pythonw.exe")] + "python.exe"
        if os.path.exists(alternativa):
            return alternativa
    return exe


class AbaPlaca(QWidget):
    def __init__(self, janela):
        super().__init__()
        self.janela = janela
        self.proc = None        # tarefa em andamento (compila/grava/foto)
        self.monitor = None     # processo do monitor serial
        self.buffers = {}       # pedaços de linha ainda sem '\n', por processo
        self.depois = None      # tarefa a rodar quando a atual der certo
        self.espera_foto = None  # (arquivos antes, prazo) enquanto espera uma foto
        self.ultima_foto = None
        self.ultimo_vivo = 0.0

        self._monta()
        self.relogio = QTimer(self)
        self.relogio.timeout.connect(self._tique)
        self.relogio.start(200)

    def _monta(self):
        raiz = QHBoxLayout(self)
        lado = QVBoxLayout()

        self.workspace = QLineEdit(placa.WORKSPACE)
        self.projeto = QLineEdit(placa.PROJETO)
        g = QGroupBox("Projeto do CubeIDE")
        form = QFormLayout(g)
        form.addRow("Workspace", self.workspace)
        form.addRow("Projeto", self.projeto)
        form.addRow(dica("Para compilar aqui, o CubeIDE precisa estar fechado."))
        lado.addWidget(g)

        self.botoes_tarefa = [
            botao("Compilar", lambda: self.tarefa("compila")),
            botao("Gravar (USB/DFU)", lambda: self.tarefa("grava")),
            botao("Compilar + gravar", lambda: self.tarefa("compila", depois="grava"),
                  principal=True),
        ]
        lado.addWidget(caixa("Firmware", *self.botoes_tarefa,
                             dica("Se o console pedir: segure BOOT, aperte RESET, solte BOOT.")))

        self.indicador = QLabel()
        self.status_placa = QLabel()  # última linha "status: ..." da placa
        self.status_placa.setWordWrap(True)
        self.status_placa.setStyleSheet("font-size: 8pt;")
        self._indicador(False)
        self.botao_monitor = botao("Abrir monitor serial", self.alterna_monitor)
        self.mostrar_vivo = QCheckBox("Mostrar 'vivo' e 'status' no console")
        lado.addWidget(caixa("Conversa com a placa", self.indicador, self.status_placa,
                             self.botao_monitor,
                             botao("PING", lambda: self.envia("PING")),
                             self.mostrar_vivo))
        lado.addStretch(1)

        lado_w = QWidget()
        lado_w.setLayout(lado)
        raiz.addWidget(painel_rolavel(lado_w, 300))

        direita = QVBoxLayout()
        cabecalho = QHBoxLayout()
        cabecalho.addWidget(QLabel("Console"))
        cabecalho.addStretch(1)
        cabecalho.addWidget(botao("Limpar", lambda: self.console.clear()))
        direita.addLayout(cabecalho)
        self.console = QPlainTextEdit()
        self.console.setObjectName("console")
        self.console.setReadOnly(True)
        self.console.setFont(fonte_mono(10))
        self.console.setMaximumBlockCount(5000)  # não cresce para sempre
        direita.addWidget(self.console, 1)
        linha = QHBoxLayout()
        self.comando = QLineEdit()
        self.comando.setPlaceholderText("Comando para a placa (FOTO, FOTOISP, AJUSTE t c g, "
                                        "LISTA, SLOT n, K1, ESQ, DIR, OK, PING, BOOT)")
        self.comando.returnPressed.connect(lambda: self.envia(self.comando.text()))
        linha.addWidget(self.comando, 1)
        linha.addWidget(botao("Enviar", lambda: self.envia(self.comando.text())))
        direita.addLayout(linha)
        raiz.addLayout(direita, 1)

    # ------------------------------------------------------------ console
    def escreve(self, texto, cor=None):
        """Acrescenta texto sem arrastar a tela: só desce sozinho se você já estava no fim."""
        barra = self.console.verticalScrollBar()
        estava_no_fim = barra.value() >= barra.maximum() - 3
        posicao = barra.value()
        cursor = QTextCursor(self.console.document())  # cursor próprio: não mexe na seleção
        cursor.movePosition(QTextCursor.MoveOperation.End)
        formato = QTextCharFormat()
        formato.setForeground(QColor(cor or TEXTO))
        cursor.insertText(texto, formato)
        barra.setValue(barra.maximum() if estava_no_fim else posicao)

    def _indicador(self, vivo, n=None):
        if vivo:
            self.indicador.setText(f"<span style='color:{VERDE}'>●</span> Placa conectada"
                                   + (f"  <span style='color:{APAGADO}'>(vivo {n})</span>"
                                      if n else ""))
        else:
            self.indicador.setText(f"<span style='color:{APAGADO}'>●</span> "
                                   f"<span style='color:{APAGADO}'>sem sinal da placa</span>")

    def _linha(self, linha):
        """Uma linha completa vinda do placa.py."""
        if linha.startswith("@@TELA "):  # quadro da tela da câmera (monitor --tela)
            self.ultimo_vivo = time.time()
            self.janela.aba_camera.recebe_quadro(linha)
            return
        m = RE_VIVO.match(linha)
        st = RE_STATUS.match(linha)
        if st:  # estado da placa (câmera, quadros por segundo): vai para o rótulo fixo
            texto = st.group(1)
            cor = VERMELHO if "erro" in texto.lower() else APAGADO
            self.status_placa.setText(f"<span style='color:{cor}'>{texto}</span>")
        if m or st or RE_BANNER.match(linha):
            self.ultimo_vivo = time.time()
            if m:
                self._indicador(True, m.group(1))
            if not self.mostrar_vivo.isChecked():
                return
        baixo = linha.lower()
        if RE_ERRO.search(baixo):
            cor = VERMELHO
        elif linha.startswith("ISP ") or "salvo " in baixo:
            cor = AMARELO
        else:
            cor = None
        self.escreve(linha + "\n", cor)
        self.janela.aba_camera.mensagem(linha, cor)

    # ------------------------------------------------------------ processos
    def _inicia(self, args, tipo):
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("PYTHONUNBUFFERED", "1")
        proc.setProcessEnvironment(env)
        proc.setWorkingDirectory(RAIZ)
        self.buffers[proc] = b""
        proc.readyReadStandardOutput.connect(lambda: self._le(proc))
        proc.finished.connect(lambda codigo, _status: self._terminou(proc, tipo, codigo))
        proc.start(python_com_console(),
                   ["-u", PLACA_PY, *args, "--workspace", self.workspace.text(),
                    "--projeto", self.projeto.text(), "--pasta", CAPTURAS])
        return proc

    def _le(self, proc):
        dados = self.buffers.get(proc, b"") + bytes(proc.readAllStandardOutput())
        *linhas, resto = dados.replace(b"\r", b"").split(b"\n")
        self.buffers[proc] = resto
        for linha in linhas:
            self._linha(linha.decode("utf-8", "replace"))

    def tarefa(self, comando, depois=None):
        if self.proc is not None:
            QMessageBox.information(self, "Placa", "Espere a tarefa atual terminar.")
            return
        if comando == "grava" and self.monitor is not None:
            self.para_monitor()  # a gravação precisa da porta COM livre
        self.escreve(f"\n$ placa.py {comando}\n", VERDE)
        self.janela.status(f"{comando}...")
        self.depois = depois
        self.proc = self._inicia([comando], comando)
        for b in self.botoes_tarefa:
            b.setEnabled(False)

    def alterna_monitor(self):
        if self.monitor is None:
            self.escreve("\n$ placa.py monitor\n", VERDE)
            self.monitor = self._inicia(["monitor", "--tela"], "monitor")
            self.botao_monitor.setText("Fechar monitor serial")
        else:
            self.para_monitor()

    def para_monitor(self):
        if self.monitor is not None:
            proc, self.monitor = self.monitor, None
            proc.kill()
            proc.waitForFinished(2000)
            self.botao_monitor.setText("Abrir monitor serial")
            self.escreve("[monitor fechado]\n", VERDE)
            self._indicador(False)

    def envia(self, texto, eco=True):
        texto = texto.strip()
        if not texto:
            return
        if self.monitor is None:
            QMessageBox.information(self, "Placa", "Abra o monitor serial antes de enviar "
                                                   "comandos.")
            return
        self.monitor.write((texto + "\n").encode())
        if eco:
            self.escreve(f"> {texto}\n", VERDE)
        self.comando.clear()

    def aplica_isp_placa(self, temperatura=None, contraste=None, gama=None):
        """Envia os três perfis juntos para não haver sobrescrita de comandos no firmware."""
        if self.monitor is None:
            QMessageBox.information(self, "Placa", "Abra o monitor serial antes de aplicar os ajustes.")
            return
        temperatura = 0 if temperatura is None else temperatura
        contraste = 1 if contraste is None else contraste
        gama = 1 if gama is None else gama
        gamas = (12, 16, 20)
        comando = f"AJUSTE {temperatura} {contraste} {gamas[gama]}"
        self.envia(comando)

    def pede_foto(self, comando):
        """Manda um comando que devolve uma imagem (ex.: SLOT 3) e mostra quando chegar."""
        if self.monitor is None:
            QMessageBox.information(self, "Placa", "Conecte à placa (monitor serial) antes.")
            return
        self.espera_foto = (set(glob.glob(os.path.join(CAPTURAS, "*"))), time.time() + 15)
        self.envia(comando)
        self.janela.status("Esperando a foto...")

    def foto(self, com_isp):
        antes = set(glob.glob(os.path.join(CAPTURAS, "*")))
        if self.monitor is not None:  # a porta já está aberta: pede pelo próprio monitor
            self.envia("FOTOISP" if com_isp else "FOTO")
        elif self.proc is None:
            self.escreve(f"\n$ placa.py foto{' --isp' if com_isp else ''}\n", VERDE)
            self.proc = self._inicia(["foto"] + (["--isp"] if com_isp else []), "foto")
        else:
            QMessageBox.information(self, "Placa", "Espere a tarefa atual terminar.")
            return
        self.espera_foto = (antes, time.time() + 15)
        self.janela.status("Esperando a foto...")

    def _terminou(self, proc, tipo, codigo):
        resto = self.buffers.pop(proc, b"").replace(b"\r", b"")
        if resto:
            self._linha(resto.decode("utf-8", "replace"))
        if tipo == "monitor":
            if self.monitor is proc:  # caiu sozinho (placa reiniciou, cabo...)
                self.monitor = None
                self.botao_monitor.setText("Abrir monitor serial")
                self._indicador(False)
            return
        self.proc = None
        for b in self.botoes_tarefa:
            b.setEnabled(True)
        ok = codigo == 0
        self.escreve(f"[{tipo}: {'ok' if ok else f'falhou (código {codigo})'}]\n",
                     VERDE if ok else VERMELHO)
        self.janela.status(f"{tipo}: {'ok' if ok else 'falhou'}")
        if not ok:
            self.depois = None
        elif self.depois:
            proximo, self.depois = self.depois, None
            self.tarefa(proximo)
        elif tipo == "grava":
            QTimer.singleShot(1500, self.alterna_monitor)  # firmware novo: abre o monitor

    def _tique(self):
        if self.ultimo_vivo and time.time() - self.ultimo_vivo > 3:
            self.ultimo_vivo = 0.0
            self._indicador(False)
        if not self.espera_foto:
            return
        antes, prazo = self.espera_foto
        novos = sorted(set(glob.glob(os.path.join(CAPTURAS, "*"))) - antes, key=os.path.getmtime)
        # só arquivos que já terminaram de ser gravados: parados há 0,5 s e, no caso
        # do .raw, com o .txt de metadados (gravado depois) ao lado
        prontos = [n for n in novos if not n.endswith(".txt")
                   and time.time() - os.path.getmtime(n) > 0.5
                   and (not n.endswith(".raw")
                        or os.path.exists(os.path.splitext(n)[0] + ".txt"))]
        if prontos:
            self.espera_foto = None
            try:
                self.mostra_foto(prontos[-1])
            except Exception as e:  # arquivo estranho: avisa em vez de sumir calado
                self.escreve(f"[não consegui mostrar {os.path.basename(prontos[-1])}: {e}]\n",
                             VERMELHO)
        elif time.time() > prazo:
            self.espera_foto = None
            self.janela.status("A foto não chegou")

    # ------------------------------------------------------------ fotos
    def mostra_foto(self, caminho):
        self.ultima_foto = caminho
        self.janela.aba_camera.mostra_foto(caminho)
        self.janela.status(f"Foto recebida: {os.path.basename(caminho)}")

    def manda_para_isp(self):
        if self.ultima_foto and self.ultima_foto.endswith(".raw"):
            self.janela.abas.setCurrentWidget(self.janela.aba_isp)
            self.janela.aba_isp.abre_raw(self.ultima_foto)

    def abre_pasta(self):
        os.makedirs(CAPTURAS, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(CAPTURAS))

    def encerra(self):
        for p in (self.proc, self.monitor):
            if p is not None and p.state() != QProcess.ProcessState.NotRunning:
                p.kill()
                p.waitForFinished(2000)


# ====================================================================== aba Câmera

TELA_L, TELA_A = 160, 128  # framebuffer da câmera (firmware/gui/gui.h): a LCD de 1,8" deitada


class Visor(QWidget):
    """O framebuffer da câmera ampliado, com os pixels nítidos, numa "carcaça" escura.
    A rodinha do mouse sobre ele gira o encoder."""
    girou = pyqtSignal(int)

    def __init__(self):
        super().__init__()
        self.imagem = None
        self.zoom = 3
        self.aviso = "Sem imagem.\nConecte à placa (botão ao lado)."
        self._tamanho()

    def _tamanho(self):
        self.setFixedSize(TELA_L * self.zoom + 40, TELA_A * self.zoom + 40)

    def muda_zoom(self, zoom):
        self.zoom = zoom
        self._tamanho()
        self.update()

    def mostra(self, imagem):
        self.imagem = imagem
        self.update()

    def paintEvent(self, _evento):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QColor(BORDA))
        p.setBrush(QColor("#0d0e10"))
        p.drawRoundedRect(self.rect().adjusted(1, 1, -2, -2), 16, 16)
        alvo = QRect(20, 20, TELA_L * self.zoom, TELA_A * self.zoom)
        if self.imagem is None:
            p.fillRect(alvo, QColor("#000000"))
            p.setPen(QColor(APAGADO))
            p.drawText(alvo, Qt.AlignmentFlag.AlignCenter, self.aviso)
        else:
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)  # pixels nítidos
            p.drawImage(alvo, self.imagem)

    def wheelEvent(self, evento):
        d = evento.angleDelta().y()
        if d:
            self.girou.emit(1 if d < 0 else -1)  # rolar para baixo = girar no sentido horário


class Knob(QDial):
    """Encoder rotativo com botão (ainda não temos o de verdade): cada passo vira ESQ/DIR."""
    passo = pyqtSignal(int)
    PASSOS = 20  # passos por volta

    def __init__(self):
        super().__init__()
        self.setRange(0, self.PASSOS - 1)
        self.setWrapping(True)
        self.setNotchesVisible(True)
        self.setFixedSize(96, 96)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setToolTip("Gire (arrastando ou com a rodinha do mouse): ESQ/DIR")
        self._ultimo = 0
        self.valueChanged.connect(self._mudou)

    def _mudou(self, valor):
        d = (valor - self._ultimo) % self.PASSOS
        if d > self.PASSOS // 2:
            d -= self.PASSOS
        self._ultimo = valor
        for _ in range(min(abs(d), 5)):  # arrasto rápido: no máximo 5 passos de uma vez
            self.passo.emit(1 if d > 0 else -1)

    def wheelEvent(self, evento):  # um passo por "clique" da rodinha (o padrão seria 3)
        d = evento.angleDelta().y()
        if d:
            self.setValue((self.value() + (1 if d < 0 else -1)) % self.PASSOS)


class AbaCamera(QWidget):
    def __init__(self, janela):
        super().__init__()
        self.janela = janela
        self.quadros = []  # horários dos últimos quadros (para os quadros/s)
        self._monta()
        self.relogio = QTimer(self)
        self.relogio.timeout.connect(self._tique)
        self.relogio.start(500)

    @property
    def placa(self):
        return self.janela.aba_placa

    def _monta(self):
        raiz = QHBoxLayout(self)

        # ---- a câmera: visor + controles
        centro = QVBoxLayout()
        centro.addStretch(1)
        self.visor = Visor()
        self.visor.girou.connect(self.gira)
        centro.addWidget(self.visor, 0, Qt.AlignmentFlag.AlignHCenter)

        controles = QHBoxLayout()
        controles.addStretch(1)
        esq = self._botao_tecla("◀", "ESQ")
        dir_ = self._botao_tecla("▶", "DIR")
        for b in (esq, dir_):
            b.setFixedSize(44, 44)
            b.setStyleSheet("font-size: 14pt; padding: 0;")
        self.knob = Knob()
        self.knob.passo.connect(self.gira)
        ok = self._botao_tecla("Apertar\n(OK)", "OK")
        k1 = self._botao_tecla("K1\nfoto", "K1", principal=True)
        k1.setFixedSize(84, 84)
        k1.setStyleSheet("border-radius: 42px; font-size: 12pt;")
        for w in (esq, self.knob, dir_):
            controles.addWidget(w, 0, Qt.AlignmentFlag.AlignVCenter)
        controles.addSpacing(8)
        controles.addWidget(ok, 0, Qt.AlignmentFlag.AlignVCenter)
        controles.addSpacing(30)
        controles.addWidget(k1, 0, Qt.AlignmentFlag.AlignVCenter)
        controles.addStretch(1)
        centro.addSpacing(10)
        centro.addLayout(controles)
        self.ultima_tecla = QLabel(" ")
        self.ultima_tecla.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.ultima_tecla.setStyleSheet(f"color: {APAGADO};")
        centro.addWidget(self.ultima_tecla)
        atalhos = dica("Teclado: Espaço = K1 · ← → = girar · Enter = apertar o knob. "
                       "A rodinha do mouse sobre a tela também gira.")
        atalhos.setAlignment(Qt.AlignmentFlag.AlignCenter)
        centro.addWidget(atalhos)
        centro.addStretch(1)
        raiz.addLayout(centro, 1)

        # ---- painel lateral
        lado = QVBoxLayout()
        self.estado = QLabel()
        self.estado.setWordWrap(True)
        self.botao_conectar = botao("Conectar à placa", self.conecta, principal=True)
        lado.addWidget(caixa("Conexão", self.estado, self.botao_conectar,
                             dica("Usa a mesma conexão da aba Diagnóstico (uma porta COM "
                                  "só pode ser aberta por um programa).")))

        self.figura_foto = Figure(figsize=(2.6, 1.8), layout="constrained")
        self.canvas_foto = FigureCanvasQTAgg(self.figura_foto)
        self.canvas_foto.setMinimumHeight(145)
        self.botao_isp_pc = botao("Abrir RAW no ISP e analisar", self.placa.manda_para_isp)
        self.botao_isp_pc.setEnabled(False)
        lado.addWidget(caixa(
            "Captura",
            botao("Capturar RAW", lambda: self.placa.foto(False), principal=True),
            botao("Capturar com ISP da placa", lambda: self.placa.foto(True)),
            self.canvas_foto,
            self.botao_isp_pc,
            botao("Abrir pasta de capturas", self.placa.abre_pasta),
            dica("RAW permite analisar as etapas no PC. A foto com ISP mostra o resultado "
                 "processado pelo hardware.")))

        self.slot = QSpinBox()
        self.slot.setRange(0, 255)
        self.slot.setPrefix("slot ")
        linha_slot = QHBoxLayout()
        linha_slot.addWidget(self.slot, 1)
        linha_slot.addWidget(botao("Baixar", lambda: self.placa.pede_foto(
            f"SLOT {self.slot.value()}")))
        slot_w = QWidget()
        slot_w.setLayout(linha_slot)
        slot_w.layout().setContentsMargins(0, 0, 0, 0)
        lado.addWidget(caixa(
            "Cartão SD da placa",
            botao("Listar fotos (LISTA)", lambda: self.placa.envia("LISTA")),
            botao("Baixar a foto da galeria / a última", lambda: self.placa.pede_foto("SLOT")),
            slot_w,
            dica("A foto vem pelo USB, aparece acima e é salva em capturas/.")))

        self.zoom = QComboBox()
        self.zoom.addItems(["2x", "3x", "4x"])
        self.zoom.setCurrentIndex(1)
        self.zoom.currentIndexChanged.connect(lambda i: self.visor.muda_zoom(i + 2))
        lado.addWidget(caixa("Tela", self.zoom,
                             botao("Salvar a tela como PNG", self.salva_png)))

        self.log = QPlainTextEdit()
        self.log.setObjectName("console")
        self.log.setReadOnly(True)
        self.log.setFont(fonte_mono(9))
        self.log.setMaximumBlockCount(500)
        lado.addWidget(caixa("Mensagens da placa", self.log), 1)

        lado_w = QWidget()
        lado_w.setLayout(lado)
        raiz.addWidget(painel_rolavel(lado_w, 330))

        # atalhos de teclado (só com esta aba aberta)
        for tecla, acao in ((Qt.Key.Key_Space, lambda: self.tecla("K1")),
                            (Qt.Key.Key_Left, lambda: self.gira(-1)),
                            (Qt.Key.Key_Right, lambda: self.gira(1)),
                            (Qt.Key.Key_Return, lambda: self.tecla("OK")),
                            (Qt.Key.Key_Enter, lambda: self.tecla("OK"))):
            atalho = QShortcut(QKeySequence(tecla), self)
            atalho.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            atalho.activated.connect(acao)
        self._atualiza_estado()

    def _botao_tecla(self, texto, comando, principal=False):
        b = botao(texto, lambda: self.tecla(comando), principal)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # o Espaço é do K1, não do botão com foco
        b.setMinimumHeight(44)
        return b

    # ------------------------------------------------------------ botões -> placa
    def tecla(self, comando):
        if self.placa.monitor is None:
            self.janela.status("Conecte à placa para usar os botões.")
            return
        self.placa.envia(comando, eco=False)
        nomes = {"K1": "K1 (foto)", "OK": "apertou o knob", "ESQ": "girou ◀", "DIR": "girou ▶"}
        self.ultima_tecla.setText(f"→ {nomes.get(comando, comando)}")

    def gira(self, passo):
        self.tecla("DIR" if passo > 0 else "ESQ")

    def conecta(self):
        self.placa.alterna_monitor()
        self._atualiza_estado()

    # ------------------------------------------------------------ placa -> tela
    def recebe_quadro(self, linha):
        try:
            _, w, h, dados = linha.split(" ", 3)
            w, h = int(w), int(h)
            pixels = zlib.decompress(base64.b64decode(dados))
            if len(pixels) != w * h * 2:
                return
        except (ValueError, zlib.error):
            return
        # RGB565 little-endian = QImage.Format_RGB16 no PC (x86 também é little-endian)
        self.visor.mostra(QImage(pixels, w, h, 2 * w, QImage.Format.Format_RGB16).copy())
        agora = time.time()
        self.quadros = [t for t in self.quadros if agora - t < 2.0] + [agora]

    def mensagem(self, linha, cor=None):
        cursor = QTextCursor(self.log.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        formato = QTextCharFormat()
        formato.setForeground(QColor(cor or TEXTO))
        cursor.insertText(linha + "\n", formato)
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def salva_png(self):
        if self.visor.imagem is None:
            QMessageBox.information(self, "Tela", "Ainda não chegou nenhuma tela da placa.")
            return
        os.makedirs(CAPTURAS, exist_ok=True)
        i = 0
        while os.path.exists(os.path.join(CAPTURAS, f"tela_{i:02d}.png")):
            i += 1
        nome = os.path.join(CAPTURAS, f"tela_{i:02d}.png")
        self.visor.imagem.scaled(TELA_L * 4, TELA_A * 4,
                                 Qt.AspectRatioMode.IgnoreAspectRatio,
                                 Qt.TransformationMode.FastTransformation).save(nome)
        self.janela.status(f"Tela salva em {nome}")

    def mostra_foto(self, caminho):
        """Mostra na tela de Captura a imagem recebida pelo monitor serial."""
        self.figura_foto.clear()
        ax = self.figura_foto.add_subplot(111)
        ax.axis("off")
        if caminho.lower().endswith(".raw"):
            txt = os.path.splitext(caminho)[0] + ".txt"
            meta = isp.le_meta(txt) if os.path.exists(txt) else {"largura": 320, "altura": 240}
            img = isp.le_raw(caminho, int(meta["largura"]), int(meta["altura"]))
            ax.imshow(img, cmap="gray", vmin=0, vmax=255)
            self.botao_isp_pc.setEnabled(True)
        else:
            ax.imshow(matplotlib.image.imread(caminho))
            self.botao_isp_pc.setEnabled(False)
        ax.set_title(os.path.basename(caminho), fontsize=8)
        self.canvas_foto.draw()

    # ------------------------------------------------------------ estado
    def _atualiza_estado(self):
        conectado = self.placa.monitor is not None
        self.botao_conectar.setText("Desconectar" if conectado else "Conectar à placa")
        if not conectado:
            texto, cor = "desconectado", APAGADO
        elif not self.quadros:
            texto, cor = "conectado, esperando a tela...", AMARELO
        else:
            fps = len(self.quadros) / 2.0
            texto, cor = f"conectado · tela a {fps:.0f} quadros/s", VERDE
        self.estado.setText(f"<span style='color:{cor}'>●</span> {texto}")

    def _tique(self):
        agora = time.time()
        self.quadros = [t for t in self.quadros if agora - t < 2.0]
        self._atualiza_estado()


# ====================================================================== janela

class Janela(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Câmera Digital Embarcada — ISP")
        # Não cria uma janela maior que a área útil do monitor. Em 1366x768 isso
        # evita que a barra de status e os controles inferiores fiquem fora da tela.
        tela = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1400, tela.width() - 24), min(820, tela.height() - 24))
        self.abas = QTabWidget()
        self.aba_isp = AbaISP(self)
        self.aba_placa = AbaPlaca(self)
        self.aba_camera = AbaCamera(self)
        self.abas.addTab(self.aba_isp, "ISP e análise")
        self.abas.addTab(self.aba_camera, "Captura")
        self.abas.addTab(self.aba_placa, "Diagnóstico")
        self.setCentralWidget(self.abas)
        self.status("Pronto")

    def status(self, texto):
        self.statusBar().showMessage(texto)

    def closeEvent(self, evento):
        self.aba_placa.encerra()
        super().closeEvent(evento)


def main():
    app = QApplication(sys.argv)
    aplica_tema(app)
    janela = Janela()
    janela.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
