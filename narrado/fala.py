"""Fala: transcrição por trechos, voz de IA e a edição automática das tomadas.

Edição automática (o que eu fazia à mão): cada trecho falado é alinhado ao roteiro. Quando a mesma
parte do roteiro aparece mais de uma vez (você errou e repetiu), fica só a ÚLTIMA versão; o que
foi dito antes e regravado depois é descartado. A legenda usa a grafia do roteiro (nomes próprios,
números, pontuação) sempre que a palavra falada corresponde a ela.
"""
import os
import re
import subprocess
from difflib import SequenceMatcher

from comum import norm, run

SILENCIO_DB = -38
SILENCIO_MIN = 0.22


# ---------------------------------------------------------------- transcrição
def _audio16k(src):
    import numpy as np
    raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", src, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768


def trechos_de_fala(src):
    """Divide a gravação nos silêncios: cada tentativa/regravação vira um trecho separado."""
    r = run(["ffmpeg", "-hide_banner", "-i", src, "-af", f"silencedetect=n={SILENCIO_DB}dB:d={SILENCIO_MIN}",
             "-f", "null", "-"])
    ini = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    fim = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    out, cur = [], 0.0
    for s, e in zip(ini, fim):
        if s - cur > 0.15:
            out.append((max(cur - 0.08, 0), s + 0.08))
        cur = e
    return out, cur


# modo "pacote" (vários trechos por janela do Whisper): mais rápido em tese, mas no teste lado a lado ganhou
# pouco tempo e errou mais (palavra trocando de tomada). O padrão é "isolado": cada trecho sozinho.
JANELA = 26.0      # s de fala por chamada do Whisper (ele sempre processa janelas de 30 s)
SEPARADOR = 1.5    # silêncio entre trechos empacotados na mesma janela


def _empacotar(trechos):
    """Agrupa trechos numa mesma janela do Whisper. Ele gasta o mesmo tempo para 1 s ou 30 s de áudio;
    transcrever 60+ trechos um a um (gravação com muitos erros) levava mais de 15 min.

    Os trechos são intercalados (janela k recebe os trechos k, k+G, k+2G...): tomadas repetidas da mesma frase
    ficam lado a lado na gravação e, se caíssem na mesma janela, o Whisper juntaria/omitiria a repetição.
    """
    n = len(trechos)
    durs = [b - a for a, b in trechos]
    g = max(1, int(-(-(sum(durs) + SEPARADOR * n) // JANELA)))
    while True:
        grupos = [list(range(k, n, g)) for k in range(g)]
        if g >= n or all(sum(durs[i] for i in gr) + SEPARADOR * (len(gr) - 1) <= JANELA or len(gr) == 1
                         for gr in grupos):
            return [gr for gr in grupos if gr]
        g += 1


def _distribuir(segs, mapa, trechos):
    """Devolve cada palavra de uma janela empacotada ao seu trecho, com o tempo na gravação original.

    O tempo por palavra do Whisper escorrega para o silêncio entre trechos (fim de frase atrasado, começo
    adiantado), então a decisão é por SEGMENTO (frase), cujo tempo é mais confiável: o segmento vai inteiro para
    o trecho com que mais se sobrepõe. Só um segmento que atravessa dois trechos é dividido palavra a palavra,
    pelo ponto confiável de cada uma (início dentro de um trecho; senão o fim; senão o mais próximo).
    """
    def sobre(a0, a1, b0, b1):
        return max(0.0, min(a1, b1) - max(a0, b0))

    def por_palavra(ws, we):
        for m in mapa:
            if m[0] - 0.05 <= ws <= m[1]:
                return m
        for m in mapa:
            if m[0] <= we <= m[1] + 0.05:
                return m
        meio = (ws + we) / 2
        return min(mapa, key=lambda m: min(abs(meio - m[0]), abs(meio - m[1])))

    saida = []
    for s0, s1, palavras in segs:
        if not palavras:
            continue
        s0, s1 = min(s0, palavras[0][1]), max(s1, palavras[-1][2])
        ov = [sobre(s0, s1, m[0], m[1]) for m in mapa]
        tocados = [k for k, v in enumerate(ov) if v > 0.25]
        unico = mapa[max(range(len(mapa)), key=lambda k: ov[k])] if len(tocados) <= 1 and max(ov) > 0 else None
        for t, ws, we in palavras:
            ini, fim, ci = unico or por_palavra(ws, we)
            a = trechos[ci][0]
            x0 = min(max(ws, ini), fim)
            x1 = min(max(we, x0), fim)
            saida.append({"w": t, "s": round(a + x0 - ini, 3), "e": round(a + x1 - ini, 3), "c": ci})
    # palavra espremida (tempo zero no fim/começo do trecho): divide o tempo com a vizinha, para a legenda
    # aparecer e o corte não engolir o som dela
    for k, w in enumerate(saida):
        if w["e"] - w["s"] >= 0.06:
            continue
        ant = saida[k - 1] if k and saida[k - 1]["c"] == w["c"] else None
        prox = saida[k + 1] if k + 1 < len(saida) and saida[k + 1]["c"] == w["c"] else None
        if ant and ant["e"] - ant["s"] > 0.2 and w["s"] >= ant["e"] - 0.01:
            corte = round(max(ant["s"] + 0.1, ant["e"] - 0.3), 3)
            ant["e"], w["s"] = corte, corte
            w["e"] = max(w["e"], round(corte + 0.1, 3))
        elif prox and prox["e"] - prox["s"] > 0.2 and w["e"] <= prox["s"] + 0.01:
            corte = round(min(prox["e"] - 0.1, prox["s"] + 0.3), 3)
            w["s"] = min(w["s"], round(corte - 0.1, 3))
            w["e"], prox["s"] = corte, corte
    return saida


def transcrever(src, modelo="medium", dicas="", modo="paralelo", model=None):
    """Transcreve os trechos falados com tempo por palavra; cada palavra sabe de qual trecho (tomada) veio.

    Trechos curtos são empacotados (com silêncio entre eles) numa mesma janela do Whisper, e cada palavra
    volta para o seu trecho pelo instante em que foi dita.
    """
    import numpy as np
    from faster_whisper import WhisperModel
    audio = _audio16k(src)
    dur = len(audio) / 16000
    trechos, ultimo_fim = trechos_de_fala(src)
    if dur - ultimo_fim > 0.15:
        trechos.append((max(ultimo_fim - 0.08, 0), dur))
    if not trechos:
        trechos = [(0, dur)]
    if modo != "paralelo":
        model = model or WhisperModel(modelo, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
    palavras = []
    if modo == "lote":
        # cada trecho continua sozinho (mesmo resultado do "isolado": tomadas não se misturam), mas o Whisper
        # processa vários trechos de uma vez (lote) — gravação longa de 15-20 min fica várias vezes mais rápida
        from faster_whisper import BatchedInferencePipeline
        lote = BatchedInferencePipeline(model=model)
        curtos = [(ci, a, b) for ci, (a, b) in enumerate(trechos) if b - a <= 28]
        longos = [(ci, a, b) for ci, (a, b) in enumerate(trechos) if b - a > 28]
        if curtos:
            res, _ = lote.transcribe(audio, language="pt", word_timestamps=True, vad_filter=False,
                                     clip_timestamps=[{"start": a, "end": b} for _, a, b in curtos],
                                     beam_size=5, initial_prompt=dicas or None, batch_size=8,
                                     condition_on_previous_text=False)
            for sg in res:
                for w in (sg.words or []):
                    t = w.word.strip()
                    if not t:
                        continue
                    meio = (w.start + w.end) / 2
                    ci = next((c for c, a, b in curtos if a - 0.05 <= meio <= b + 0.05), None)
                    if ci is None:
                        ci = min(curtos, key=lambda x: min(abs(meio - x[1]), abs(meio - x[2])))[0]
                    palavras.append({"w": t, "s": round(w.start, 3), "e": round(w.end, 3), "c": ci})
        for ci, a, b in longos:  # trecho com mais de 28 s: sozinho (o lote só aceita até 30 s)
            seg = audio[int(a * 16000):int(b * 16000)]
            res, _ = model.transcribe(seg, language="pt", word_timestamps=True, vad_filter=False,
                                      condition_on_previous_text=False, beam_size=5, initial_prompt=dicas or None)
            for sg in res:
                for w in sg.words:
                    t = w.word.strip()
                    if t:
                        palavras.append({"w": t, "s": round(a + w.start, 3), "e": round(a + w.end, 3), "c": ci})
        palavras.sort(key=lambda w: (w["c"], w["s"]))
        print(f"transcrição (lote): {len(trechos)} trechos, {len(palavras)} palavras", flush=True)
        return palavras
    if modo == "paralelo":
        # igual ao "isolado" (cada trecho sozinho, mesmo resultado), mas 2 trechos por vez em paralelo:
        # o Whisper não usa bem os 4 núcleos numa janela só
        from concurrent.futures import ThreadPoolExecutor
        nucleos = os.cpu_count() or 4
        par = WhisperModel(modelo, device="cpu", compute_type="int8", cpu_threads=max(1, nucleos // 2),
                           num_workers=2) if model is None or getattr(model, "_bruto_par", False) is False else model

        def um(ci):
            a, b = trechos[ci]
            seg = audio[int(a * 16000):int(b * 16000)]
            res, _ = par.transcribe(seg, language="pt", word_timestamps=True, vad_filter=False,
                                    condition_on_previous_text=False, beam_size=5, initial_prompt=dicas or None)
            return [{"w": w.word.strip(), "s": round(a + w.start, 3), "e": round(a + w.end, 3), "c": ci}
                    for sg in res for w in sg.words if w.word.strip()]
        with ThreadPoolExecutor(max_workers=2) as ex:
            for lst in ex.map(um, range(len(trechos))):
                palavras += lst
        print(f"transcrição (paralelo): {len(trechos)} trechos, {len(palavras)} palavras", flush=True)
        return palavras
    if modo in ("isolado", "curto"):
        # cada trecho sozinho (mais fiel; "curto" usa janela do tamanho do trecho em vez de 30 s)
        for ci, (a, b) in enumerate(trechos):
            seg = audio[int(a * 16000):int(b * 16000)]
            extra = {"chunk_length": int(min(30, max(8, -(-(b - a + 1) // 1))))} if modo == "curto" else {}
            res, _ = model.transcribe(seg, language="pt", word_timestamps=True, vad_filter=False,
                                      condition_on_previous_text=False, beam_size=5,
                                      initial_prompt=dicas or None, **extra)
            for sg in res:
                for w in sg.words:
                    t = w.word.strip()
                    if t:
                        palavras.append({"w": t, "s": round(a + w.start, 3), "e": round(a + w.end, 3), "c": ci})
        print(f"transcrição ({modo}): {len(trechos)} trechos, {len(palavras)} palavras", flush=True)
        return palavras
    sep = np.zeros(int(SEPARADOR * 16000), np.float32)
    grupos = _empacotar(trechos)
    for grupo in grupos:
        partes, mapa, pos = [], [], 0.0  # mapa: (início no pacote, fim no pacote, trecho)
        for k, ci in enumerate(grupo):
            a, b = trechos[ci]
            seg = audio[int(a * 16000):int(b * 16000)]
            if k:
                partes.append(sep)
                pos += SEPARADOR
            partes.append(seg)
            mapa.append((pos, pos + len(seg) / 16000, ci))
            pos += len(seg) / 16000
        res, _ = model.transcribe(np.concatenate(partes), language="pt", word_timestamps=True, vad_filter=False,
                                  condition_on_previous_text=False, beam_size=5,
                                  initial_prompt=dicas or None)
        segs = [(sg.start, sg.end, [(w.word.strip(), w.start, w.end) for w in sg.words if w.word.strip()])
                for sg in res]
        doja = _distribuir(segs, mapa, trechos)
        palavras += doja
    palavras.sort(key=lambda w: (w["c"], w["s"]))  # as janelas são intercaladas: volta à ordem da gravação
    print(f"transcrição: {len(trechos)} trechos em {len(grupos)} janelas, {len(palavras)} palavras", flush=True)
    return palavras


def voz_ia(texto, destino, voz="pt-BR-AntonioNeural", ritmo="+4%"):
    """Gera a narração por IA (Edge TTS, gratuito) com o tempo de cada palavra."""
    import asyncio
    import edge_tts

    async def _go():
        com = edge_tts.Communicate(texto, voz, rate=ritmo, boundary="WordBoundary")
        pal = []
        with open(destino, "wb") as f:
            async for ch in com.stream():
                if ch["type"] == "audio":
                    f.write(ch["data"])
                elif ch["type"] == "WordBoundary":
                    s = ch["offset"] / 1e7
                    pal.append({"w": ch["text"], "s": round(s, 3), "e": round(s + ch["duration"] / 1e7, 3), "c": 0})
        return pal
    return asyncio.run(_go())


# ---------------------------------------------------------------- alinhamento ao roteiro
def tokens_roteiro(cenas):
    """Lista de palavras do roteiro: (normalizada, cena, palavra original com pontuação)."""
    out = []
    for ci, c in enumerate(cenas):
        # "74 por cento" vira um token só, "74%": casa com o "74" que o Whisper ouve e a legenda mostra o %
        texto = re.sub(r"(\d[\d.,]*)\s+por\s+cento\b", r"\1%", c["texto"], flags=re.I)
        for w in texto.split():
            n = norm(w)
            if n:
                out.append((n, ci, w))
    return out


_sim_cache = {}


NUM_EN = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
          "8": "eight", "9": "nine"}
NUM_PT = {"0": "zero", "1": "um", "2": "dois", "3": "tres", "4": "quatro", "5": "cinco", "6": "seis", "7": "sete",
          "8": "oito", "9": "nove"}


def sim(a, b):
    k = (a, b)
    if k not in _sim_cache and (re.search(r"\d", a) and re.search(r"[a-z]", a + b)):
        # "5m" x "fivem", "4k" x "quatrok": compara também com os dígitos por extenso
        r = max(_sim_base(a, b), *(_sim_base("".join(t.get(ch, ch) for ch in a), b) for t in (NUM_EN, NUM_PT)))
        _sim_cache[k] = r
    return _sim_base(a, b) if k not in _sim_cache else _sim_cache[k]


def _sim_base(a, b):
    k = ("base", a, b)
    if k not in _sim_cache:
        r = 1.0 if a == b else SequenceMatcher(None, a, b).ratio()
        if r < 0.85 and len(a) >= 4 and len(b) > len(a) and b.startswith(a):
            r = 0.85  # palavra cortada no meio pelo Whisper ("Grave..." de "Graveyard")
        _sim_cache[k] = r
    return _sim_cache[k]


def _alinha_trecho(S, C, esperado):
    """Melhor posição do trecho C dentro do roteiro S.

    Variações da mesma palavra ("missões"/"missão") contam como iguais dentro da janela, e janelas
    longe de onde a fala deveria estar (logo depois do trecho anterior, ou voltando um pouco numa
    regravação) perdem pontos. Devolve (inicio, nota, opcodes, C_canonico).
    """
    Sn = [s[0] for s in S]
    n = len(C)
    melhor = (0, -9.0, None, C)
    frente = (0, -9.0, None, C)  # melhor posição logo em seguida ao trecho anterior
    for p in range(0, max(1, len(Sn) - max(1, n // 2) + 1)):
        janela = Sn[p:p + n + 3]
        cc = []
        for t in C:
            alvo = max(janela, key=lambda v: sim(t, v)) if janela else t
            if t.isdigit() and len(t) >= 4 and t[:-3] in janela:
                cc.append(t[:-3])  # "R$ 157.000" dito, "157 mil" no roteiro
                continue
            cc.append(alvo if (len(t) >= 3 or re.search(r"\d[a-z]", t)) and sim(t, alvo) >= 0.75 else t)
        sm = SequenceMatcher(None, janela, cc, autojunk=False)
        r = sm.ratio()
        # trecho curto (até 6 palavras): a folga de +3 da janela derrubava a nota abaixo do mínimo
        # ("Segundo o Ascension Tower" contra "Segundo a Sensor Tower"). Nota pelo vão que de fato casou.
        if n <= 6 and r < 0.42:  # só resgata trecho que seria descartado; o resto alinha como sempre
            blocos = [b for b in sm.get_matching_blocks() if b.size]
            if blocos:
                vao = blocos[-1].a + blocos[-1].size - blocos[0].a
                r = max(r, 2.0 * sum(b.size for b in blocos) / (n + max(vao, n)) - 0.01 * blocos[0].a)
        d = p - esperado
        if d < -40:
            r -= 0.006 * (-40 - d)
        elif d > 8:
            r -= 0.006 * (d - 8)
        if r > melhor[1] + 1e-9 or (abs(r - melhor[1]) <= 1e-9 and abs(d) < abs(melhor[0] - esperado)):
            melhor = (p, r, sm.get_opcodes(), cc)
        if -8 <= d <= 8 and r > frente[1] + 1e-9:
            frente = (p, r, sm.get_opcodes(), cc)
    # frase que aparece duas vezes no roteiro ("na Tabela FIPE de novembro de 2026"): a fala nova casava um pouco
    # melhor com a de trás, virava "regravação" dela e tudo o que foi dito entre as duas sumia do vídeo.
    # Voltar no roteiro só quando a de trás é claramente melhor que seguir em frente.
    if n >= 4 and melhor[0] - esperado < -8 and frente[1] >= 0.5 and frente[1] >= melhor[1] - 0.12:
        return frente
    # trecho curto ("para trás.", "Mesmo à frente."): voltar dezenas de palavras por uma nota quase igual
    # fazia a tomada virar "regravação" de uma frase antiga e apagava tudo o que veio entre as duas
    if n < 4 and melhor[0] - esperado < -8 and frente[1] >= 0.4 and frente[1] >= melhor[1] - 0.05:
        return frente
    return melhor


PALAVRAS_LIGACAO = {
    "e", "o", "a", "os", "as", "de", "do", "da", "dos", "das", "em", "no", "na", "nos", "nas", "um", "uma",
    "que", "se", "por", "pra", "para", "com", "ao", "aos", "mas", "ou", "eh", "ah", "tipo", "ja", "nao",
}
ALUCINACAO = re.compile(r"legendas pela comunidade(?: (?:do |da )?amara ?\.? ?org)?|amara ?\.org|obrigad[oa] por assistir|inscreva-se no canal|"
                        r"legendado por|transcri[cç][aã]o por", re.I)


RUIDOS = {"ahem", "hmm", "hm", "hmmm", "uhm", "ehm", "mhm", "ahn"}


def tirar_alucinacao(palavras):
    """Tira as frases que o Whisper inventa no silêncio ("Legendas pela comunidade Amara.org"), mesmo quando
    vêm grudadas numa fala de verdade no mesmo trecho; o resto do trecho continua valendo."""
    fora = set()
    por_c = {}
    for k, w in enumerate(palavras):
        por_c.setdefault(w["c"], []).append(k)
    for ks in por_c.values():
        # trecho "falado rápido demais para ser real": o Whisper repetiu as dicas (nome do jogo) num ruído ou
        # respiro — ex.: "Car Parking Multiplayer 2" inteiro em 0,08 s. Gente fala no máximo ~7 palavras/s.
        ws = [palavras[k] for k in ks]
        dur = ws[-1]["e"] - ws[0]["s"]
        if len(ws) >= 2 and dur < 0.12 * len(ws) and sum(1 for w in ws if w["e"] - w["s"] < 0.03) >= len(ws) / 2:
            fora.update(ks)
            continue
        texto, pos = "", []
        for k in ks:
            ini = len(texto) + (1 if texto else 0)
            texto = f"{texto} {palavras[k]['w']}" if texto else palavras[k]["w"]
            pos.append((ini, len(texto), k))
        for m in ALUCINACAO.finditer(texto):
            for a, b, k in pos:
                if a < m.end() and b > m.start():
                    fora.add(k)
    return [w for k, w in enumerate(palavras) if k not in fora]


def _tirar_desgarradas(ws, S):
    """Palavra que o alinhamento jogou longe do resto da tomada ("Qual É O jogo" -> "nem O calendário"):
    um pedacinho de 1 ou 2 palavras de ligação, separado da sequência principal por um salto no roteiro.
    Se ficasse, contaria como "dito por último" e apagaria a frase inteira de uma tomada anterior."""
    marc = [w for w in ws if w["idx"] is not None]
    if len(marc) < 3:
        return
    corridas, atual = [], [marc[0]]
    for w in marc[1:]:
        if 0 < w["idx"] - atual[-1]["idx"] <= 3:
            atual.append(w)
        else:
            corridas.append(atual)
            atual = [w]
    corridas.append(atual)
    if len(corridas) < 2:
        return
    maior = max(corridas, key=len)

    def forte(w):  # palavra de conteúdo que realmente bate com a do roteiro naquela posição
        a = norm(w["w"])
        return a not in PALAVRAS_LIGACAO and len(a) >= 3 and sim(a, S[w["idx"]][0]) >= 0.75
    for r in corridas:
        if r is maior:
            continue
        so_ligacao = len(r) <= 2 and all(norm(w["w"]) in PALAVRAS_LIGACAO or len(norm(w["w"])) <= 2 for w in r)
        # palavra sozinha longe do resto da tomada que só "parece" a do roteiro ("Bem," -> "em" seis posições
        # atrás): roubava a posição e cortava a frase da tomada anterior ("vira | em grana viva caindo na conta?")
        if len(r) == 1:
            a1 = norm(r[0]["w"])
            if not (sim(a1, S[r[0]["idx"]][0]) == 1.0 and len(a1) >= 5):
                so_ligacao = True
        # pedaço encaixado só por posição ("Mas e você? Qual o" -> "os títulos nem o"): nenhuma palavra bate
        if so_ligacao or not any(forte(w) for w in r):
            for w in r:
                w["idx"] = None
                w.pop("rot", None)


def erro_de_ouvido(a, b, cru=""):
    """Diferença típica de transcrição, não de fala: uma letra trocada no meio da palavra ("jugar" x "jogar")
    ou palavra cortada pelo Whisper ("grave" de "graveyard"). Flexão real ("missão" x "missões") muda o final."""
    if b.startswith(a):
        # só palavra que o Whisper marcou como cortada ("Grave..."); "ganhar" x "ganharam" é flexão de verdade
        return len(a) >= 4 and len(b) > len(a) + 1 and bool(re.search(r"(\.\.\.|…|[-‐])$", cru))
    if b.endswith(a):
        return False  # contração do roteiro ("praquele") x o que foi dito ("aquele"): vale o falado
    if len(a) >= 5 and 2 <= len(b) - len(a) <= 3:
        # sílaba engolida pelo Whisper ("replay" de "roleplay"): o falado aparece inteiro, em ordem, no roteiro
        it = iter(b)
        if all(ch in it for ch in a):
            return True
    if len(a) == len(b) >= 4:
        dif = [i for i in range(len(a)) if a[i] != b[i]]
        return len(dif) == 1 and dif[0] < len(a) - 2
    return False


def juntar_hifens(palavras):
    """O Whisper separa palavra com hífen ("quinta" + "-feira", "E" + "-Day") e número decimal ("7" + ",7");
    e escreve "por cento" por extenso depois do número: junta tudo de volta ("quinta-feira", "7,7", "74%")."""
    saida = []
    for w in palavras:
        if not norm(w["w"]) or norm(w["w"]) in RUIDOS:
            continue  # traço/pontuação solta ou pigarro ("Ahem"): não é fala e atrapalha o alinhamento
        ant = saida[-1] if saida else None
        perto = ant and ant["c"] == w["c"] and w["s"] - ant["e"] < 0.35
        if perto and w["w"].startswith("-"):
            ant["w"] = ant["w"].rstrip(",.") + w["w"]
            ant["e"] = w["e"]
            continue
        if perto and re.fullmatch(r"[,.]\d+[.,!?:;]*", w["w"]) and re.fullmatch(r"\d+", ant["w"]):
            ant["w"] = ant["w"] + w["w"]  # "7" + ",7" -> "7,7"
            ant["e"] = w["e"]
            continue
        if ant and ant["c"] == w["c"] and norm(w["w"]) == "cento" and len(saida) >= 2 and norm(ant["w"]) == "por" \
                and re.search(r"\d$", saida[-2]["w"].rstrip(",.")):
            num = saida[-2]
            pont = re.search(r"[.,!?:;]+$", w["w"])
            num["w"] = num["w"].rstrip(",.") + "%" + (pont.group(0) if pont else "")
            num["e"] = w["e"]
            saida.pop()  # o "por"
            continue
        saida.append(dict(w))
    return saida


def _hesitante(w):
    """Palavra dita arrastada ou esticada sobre uma pausa: bem mais longa do que o tamanho dela pede."""
    letras = len(re.sub(r"[^\wÀ-ÿ]", "", w["w"]))
    esperado = 0.075 * letras + 0.12
    dur = w["e"] - w["s"]
    return dur > 0.75 and dur > 1.7 * esperado


def trocar_hesitacoes(palavras, S, validos):
    pontuado = lambda x: bool(re.search(r"[.,:;!?…]$", S[x][2]))
    mant = [w for w in palavras if w["manter"] and w["idx"] is not None]
    for w in mant:
        if not _hesitante(w) or not w["manter"]:
            continue
        x = w["idx"]
        a = x
        while a > 0 and not pontuado(a - 1):
            a -= 1
        b = x
        while b < len(S) - 1 and not pontuado(b):
            b += 1
        alvo = set(range(a, b + 1))
        # tomadas anteriores que disseram a frase inteira, na ordem, sem hesitar
        melhor = None
        por_c = {}
        for o in palavras:
            if o["c"] != w["c"] and o["c"] in validos and o["idx"] in alvo and o["s"] < w["s"]:
                por_c.setdefault(o["c"], []).append(o)
        for c, ws in por_c.items():
            idxs = [o["idx"] for o in ws]
            if set(idxs) != alvo or idxs != sorted(idxs) or any(_hesitante(o) for o in ws):
                continue
            if melhor is None or ws[0]["s"] > melhor[0]["s"]:
                melhor = ws
        if not melhor:
            continue
        atuais = [o for o in palavras if o["manter"] and o["c"] == w["c"] and o["idx"] in alvo]
        if len(atuais) != len(alvo):
            continue  # a frase da tomada mantida não está inteira nela: não mexe
        ini, fim = melhor[0]["s"], melhor[-1]["e"]
        a0, a1 = atuais[0]["s"], atuais[-1]["e"]
        for o in palavras:  # sai a frase hesitante inteira (inclusive palavrinhas sem correspondência)
            if o["c"] == w["c"] and a0 <= o["s"] and o["e"] <= a1:
                o["manter"] = False
        for o in palavras:  # a frase da outra tomada inteira (inclusive palavrinhas sem correspondência no meio)
            if o["c"] == melhor[0]["c"] and ini <= o["s"] and o["e"] <= fim:
                o["manter"] = True
        print(f"fala: hesitação em \"{w['w']}\" — frase \"{' '.join(S[i][2] for i in sorted(alvo))}\" "
              f"veio de uma tomada anterior", flush=True)


def editar(palavras, cenas, nomes=()):
    """Decide o que fica (última tomada de cada parte), a cena de cada palavra e o texto da legenda."""
    palavras = tirar_alucinacao(juntar_hifens(palavras))
    S = tokens_roteiro(cenas)
    por_trecho = {}
    for i, w in enumerate(palavras):
        w.update({"i": i, "idx": None, "manter": False, "cena": None, "legenda": w["w"]})
        por_trecho.setdefault(w["c"], []).append(w)

    termos_nome = {norm(t) for n in nomes for t in str(n).split() if len(norm(t)) >= 3}

    def nome_proprio(x):
        o = S[x][2]
        return any(ch.isdigit() for ch in o) or S[x][0] in termos_nome or \
            (o[:1].isupper() and x > 0 and not re.search(r"[.!?:]$", S[x - 1][2]))

    def usar_roteiro(w, x, troca=False):
        """Legenda com a grafia do roteiro só quando é a mesma palavra, um nome próprio/número, ou
        (troca=True) um erro de transcrição evidente ("graça" no lugar de "gasta").
        Variações reais da fala ("missões" x "missão", "tempo" x "tamanho") ficam como foram ditas."""
        a, b = norm(w["w"]), S[x][0]
        s = sim(a, b)
        if a.isdigit() and b.isdigit() and len(a) > len(b) and a.startswith(b):
            w["rot"] = False  # falou "R$ 85.990" onde o roteiro tem "85 mil": a legenda segue a fala
            return
        w["rot"] = s == 1.0 or nome_proprio(x) or (troca and s >= 0.55) or erro_de_ouvido(a, b, w["w"])

    # 1) alinha cada trecho ao roteiro e mapeia palavra -> posição no roteiro
    validos = set()
    esperado = 0
    for c, ws in sorted(por_trecho.items(), key=lambda kv: kv[1][0]["s"]):
        C = [norm(w["w"]) for w in ws]
        if not any(C):
            continue
        p, nota, ops, _ = _alinha_trecho(S, C, esperado)
        iguais = sum(i2 - i1 for tag, i1, i2, j1, j2 in ops if tag == "equal") if ops else 0
        # palavras de conteúdo que bateram (não conta "e", "o", "de"...): tentativa que parou no começo
        # ("E o…") não pode valer como a última tomada daquele trecho e derrubar a tomada completa
        conteudo = sum(1 for tag, i1, i2, j1, j2 in (ops or []) if tag == "equal"
                       for k in range(j1, j2) if C[k] not in PALAVRAS_LIGACAO and (len(C[k]) >= 3 or C[k].isdigit()))
        if nota < 0.42 or iguais < 2 or conteudo < 1:
            continue  # comentário fora do roteiro, ruído, teste de microfone ou começo abandonado
        validos.add(c)
        ultimo_op = len(ops) - 1
        for oi, (tag, i1, i2, j1, j2) in enumerate(ops):
            if tag == "equal":
                for k in range(i2 - i1):
                    ws[j1 + k]["idx"] = p + i1 + k
                    usar_roteiro(ws[j1 + k], p + i1 + k)
            elif tag == "replace":
                fal = ws[j1:j2]
                rot = [x for x in range(p + i1, p + i2) if x < len(S)]
                if not rot:
                    continue
                # nas pontas do trecho a janela do roteiro é folgada: encosta a parte falada no que alinhou
                if oi == 0 and len(rot) > len(fal):
                    rot = rot[-len(fal):]
                elif oi == ultimo_op and len(rot) > len(fal):
                    rot = rot[:len(fal)]
                if len(fal) == len(rot):
                    # mesma quantidade de palavras: é a mesma frase com erro de transcrição ou troca de palavra
                    ponta = oi == 0 or oi == ultimo_op
                    ant = None
                    for w, x in zip(fal, rot):
                        if oi == ultimo_op and oi > 0 and x > rot[0] and re.search(r"[.!?]$", S[x - 1][2]):
                            # fim da tomada não atravessa o ponto final do roteiro ("km | por litro" virava "Para"):
                            # a palavra antes do ponto dita por extenso ("km/l" = "km por litro") fica como foi falada
                            if ant is not None and sim(norm(ant["w"]), S[x - 1][0]) < 1.0:
                                ant["idx"] = None
                                ant.pop("rot", None)
                            break
                        ant = w
                        sx = sim(norm(w["w"]), S[x][0])
                        if ponta and sx < 0.5 and (not nome_proprio(x) or sx < 0.45):
                            continue  # palavra de ligação na ponta ("as", "mas"): não é aquela do roteiro
                        if sx < 0.75 and re.search(r"(\.\.\.|…|[-‐])$", w["w"]):
                            continue  # palavra largada no meio ("Pra quem busca…") não é a do roteiro ("ele")
                        if ponta and sx < 1.0 and norm(w["w"]) in PALAVRAS_LIGACAO and S[x][0] not in PALAVRAS_LIGACAO:
                            # "Mas" abrindo a tomada seguinte casava com "acima." (sim 0,5) do fim da frase anterior:
                            # contava como "dito por último" e cortava a última palavra da frase ("um segmento |")
                            continue
                        w["idx"] = x
                        usar_roteiro(w, x, troca=True)
                else:
                    juntos_f = "".join(norm(w["w"]) for w in fal)
                    juntos_r = "".join(S[x][0] for x in rot)
                    parecido = SequenceMatcher(None, juntos_f, juntos_r).ratio()
                    tem_nome = any(nome_proprio(x) for x in rot)
                    if parecido >= 0.7 and tem_nome:
                        # ex.: falado "of the walker", roteiro "of Dawnwalker,": a legenda segue o roteiro
                        for k, w in enumerate(fal):
                            w["idx"] = rot[min(k, len(rot) - 1)]
                            w["rot"] = True
                            if k >= len(rot):
                                w["junta"] = True  # o texto já está na palavra anterior
                    elif abs(len(fal) - len(rot)) <= 1:
                        for w, x in zip(fal, rot):  # só para saber a posição; a legenda segue o que foi dito
                            w["idx"] = x
        _tirar_desgarradas(ws, S)
        # palavra de ligação que caiu numa frase de trás ("Mesmo à frente": "à" virou o "a" de "é a perua", 5
        # posições antes de "frente"): ficando, contava como regravação e apagava "a perua do S60" da tomada certa
        marc = [w for w in ws if w["idx"] is not None]
        for k2, w in enumerate(marc[:-1]):
            if norm(w["w"]) in PALAVRAS_LIGACAO and len(norm(w["w"])) <= 2 and marc[k2 + 1]["idx"] - w["idx"] > 2 \
                    and (k2 == 0 or w["idx"] - marc[k2 - 1]["idx"] > 2):
                w["idx"] = None
        mapeados = [w["idx"] for w in ws if w["idx"] is not None]
        if mapeados and not (max(mapeados) < esperado and re.search(r"(\.\.\.|…|[-‐])$", ws[-1]["w"])):
            # tentativa largada voltando no roteiro ("Bem, na tabela FIPE de 2020, mano…") não muda onde a fala está
            esperado = max(mapeados) + 1

    # 1b) tentativa largada no meio ("Pra quem busca…") cujas partes foram todas ditas inteiras em outra tomada
    #     ("Mas, pra que ele faz sentido?"): não vale como "dita por último" e não derruba a tomada completa
    for c in list(validos):
        ws = por_trecho[c]
        if not re.search(r"(\.\.\.|…|[-‐])$", ws[-1]["w"]) or len(ws) > 8:
            continue
        meus = {w["idx"] for w in ws if w["idx"] is not None}
        outros = {w["idx"] for o, ow in por_trecho.items() if o != c and o in validos for w in ow if w["idx"] is not None}
        if meus and meus <= outros:
            validos.discard(c)

    # 2) de trás para frente: cada parte do roteiro fica só com a última vez em que foi dita
    limite = len(S) + 1
    for w in reversed(palavras):
        if w["c"] not in validos or w["idx"] is None or w.get("junta"):
            continue
        if w["idx"] < limite:
            w["manter"] = True
            limite = w["idx"]
    # sobra de palavra "juntada" acompanha a palavra anterior da mesma tomada
    for k, w in enumerate(palavras):
        if w.get("junta") and k > 0 and palavras[k - 1]["c"] == w["c"]:
            w["manter"] = palavras[k - 1]["manter"]

    # 3) palavras sem correspondência ("Mas", interjeições) ou mal alinhadas ficam se estiverem
    #    no meio de uma tomada que ficou
    for c, ws in por_trecho.items():
        if c not in validos:
            continue
        mant = [k for k, w in enumerate(ws) if w["manter"]]
        if not mant:
            continue
        a, b = mant[0], mant[-1]
        for k, w in enumerate(ws):
            abandonada = w["idx"] is None and re.search(r"(\.\.\.|…|[-‐])$", w["w"])
            if abandonada:
                continue  # palavra que você começou e largou ("Como..."): sai do áudio
            if a < k < b and not w["manter"]:
                # dentro de uma tomada mantida: só fica se não for repetição já dita depois
                if w["idx"] is None or not any(o["manter"] and o["idx"] == w["idx"] and o is not w for o in palavras):
                    w["manter"] = True
            elif k < a and w["idx"] is None and k == a - 1:
                w["manter"] = True  # palavra de ligação no começo da tomada ("Mas e pra você")

    # 3c) fim (ou começo) de frase mal ouvido: "…que ama Survival War" no lugar de "horror". Se a tomada
    #     mantida termina em palavras sem correspondência e as posições seguintes do roteiro não foram
    #     ditas em lugar nenhum, essas palavras são o final da frase: ficam (com a grafia do roteiro)
    ditos = {w["idx"] for w in palavras if w["manter"] and w["idx"] is not None}
    for c, ws in por_trecho.items():
        mant = [k for k, w in enumerate(ws) if w["manter"] and w["idx"] is not None]
        if c not in validos or not mant:
            continue
        a, b = mant[0], mant[-1]
        cauda = ws[b + 1:]
        if cauda and len(cauda) <= 2 and all(w["idx"] is None and not w["manter"] for w in cauda):
            pos = list(range(ws[b]["idx"] + 1, ws[b]["idx"] + 1 + len(cauda)))
            if all(x < len(S) and x not in ditos and S[x][1] == S[ws[b]["idx"]][1] for x in pos):
                for w, x in zip(cauda, pos):
                    w.update({"idx": x, "manter": True, "rot": True})
                    ditos.add(x)
            elif len(cauda) == 2 and pos[0] < len(S) and pos[0] not in ditos and S[pos[0]][1] == S[ws[b]["idx"]][1] \
                    and re.search(r"[.!?:]$", S[pos[0]][2]):
                # nome de uma palavra só no roteiro, ouvido como duas ("rose-engine." -> "Rhodes Dyne"),
                # fechando a frase: as duas ficam no áudio e a legenda sai com a grafia do roteiro
                cauda[0].update({"idx": pos[0], "manter": True, "rot": True})
                cauda[1].update({"idx": pos[0], "manter": True, "junta": True})
                ditos.add(pos[0])
        cabeca = ws[:a]
        if cabeca and len(cabeca) <= 2 and all(w["idx"] is None and not w["manter"] for w in cabeca):
            pos = list(range(ws[a]["idx"] - len(cabeca), ws[a]["idx"]))
            if all(x >= 0 and x not in ditos and S[x][1] == S[ws[a]["idx"]][1] for x in pos):
                for w, x in zip(cabeca, pos):
                    w.update({"idx": x, "manter": True, "rot": True})
                    ditos.add(x)

    # 3d) palavra fora do roteiro colada (sem pausa) na borda de uma tomada mantida, fechando a tomada
    #     ("bilhão | de dólares", "Isso é | mais que o dobro", "Just | See" = Justice): fica, até 3 palavras —
    #     senão o áudio corta no meio de uma frase falada de uma vez.
    COLADO = 0.12

    def abandonada(w):
        return bool(re.search(r"(\.\.\.|…|[-‐])$", w["w"]))
    for c, ws in por_trecho.items():
        if c not in validos:
            continue
        k = 0
        while k < len(ws):
            if not ws[k]["manter"]:
                k += 1
                continue
            a = k
            while k + 1 < len(ws) and ws[k + 1]["manter"]:
                k += 1
            b = k
            k += 1
            # o improviso colado só fica se fecha a tomada (vai até o fim/começo dela): senão é o começo
            # de uma tentativa que foi largada ("Você vai comprar o novo…")
            # frase do roteiro ainda sem fim (o resto foi dito com outras palavras: "US$ 0,99" falado
            # "99 centavos de dólar"): o que vem colado completa a frase, até umas palavras a mais
            limite, fecha = 3, None
            if ws[b]["idx"] is not None:
                ja = {w["idx"] for w in palavras if w["manter"] and w["idx"] is not None}
                x, resto = ws[b]["idx"], 0
                while not re.search(r"[.!?…]$", S[x][2]) and x + 1 < len(S) and S[x + 1][1] == S[ws[b]["idx"]][1]:
                    x += 1
                    if x in ja:
                        resto = 0
                        break
                    resto += 1
                if resto:
                    limite = min(8, max(3, resto + 4))
                    m = re.search(r"[.!?…]+$", S[x][2])
                    fecha = m.group(0) if m else None
            j = b + 1
            while j < len(ws) and j - b <= limite and not ws[j]["manter"] and ws[j]["idx"] is None and \
                    not abandonada(ws[j]) and ws[j]["s"] - ws[j - 1]["e"] < COLADO:
                j += 1
            if j == len(ws) and j > b + 1:
                ult = ws[b]
                for w in ws[b + 1:j]:
                    w["manter"] = True
                    w["estendida"] = True
                prim = ws[b + 1]
                if ult["idx"] is not None:
                    alvo = S[ult["idx"]][0]
                    a1, junto = norm(ult["w"]), norm(ult["w"]) + norm(prim["w"])
                    if sim(junto, alvo) > sim(a1, alvo) + 0.1 or \
                            (alvo.startswith(a1) and len(a1) < len(alvo) and sim(junto, alvo) >= 0.6):
                        prim.update({"junta": True, "idx": ult["idx"]})  # "Just"+"See" = "Justice": legenda na anterior
                        ult["rot"] = True
                ult["pontua_depois"] = ws[j - 1]["i"]
                if fecha:
                    ws[j - 1]["fecha_frase"] = fecha
            j = a - 1
            while j >= 0 and a - j <= 3 and not ws[j]["manter"] and ws[j]["idx"] is None and \
                    not abandonada(ws[j]) and ws[j + 1]["s"] - ws[j]["e"] < COLADO:
                j -= 1
            if j == -1 and a > 0:
                for w in ws[0:a]:
                    w["manter"] = True

    # 3b) improviso curto entre duas partes mantidas ("Mas e você?" no lugar de "Você"): se traz uma
    #     palavra do roteiro que ficou faltando exatamente naquele ponto, o trecho inteiro fica
    ditos_ate_aqui = {w["idx"] for w in palavras if w["manter"] and w["idx"] is not None}
    for c, ws in sorted(por_trecho.items(), key=lambda kv: kv[1][0]["s"]):
        if len(ws) > 5 or any(w["manter"] for w in ws):
            continue
        antes = [w for w in palavras if w["manter"] and w["idx"] is not None and w["e"] <= ws[0]["s"] + 0.05]
        depois = [w for w in palavras if w["manter"] and w["idx"] is not None and w["s"] >= ws[-1]["e"] - 0.05]
        if not antes or not depois:
            continue
        lacuna = [x for x in range(antes[-1]["idx"] + 1, depois[0]["idx"]) if x not in ditos_ate_aqui]
        achou = None
        for w in ws:
            for x in lacuna:
                if sim(norm(w["w"]), S[x][0]) >= 0.75:
                    achou = (w, x)
                    break
            if achou:
                break
        if not achou and lacuna and len(ws) <= 3 and len(lacuna) <= 3 and abs(len(ws) - len(lacuna)) <= 1 \
                and lacuna == list(range(lacuna[0], lacuna[0] + len(lacuna))) \
                and re.search(r"[.!?]$", S[lacuna[-1]][2]) and (lacuna[0] == 0 or re.search(r"[.!?:]$", S[lacuna[0] - 1][2])) \
                and not any(re.search(r"(\.\.\.|…|[-‐])$", o["w"]) for o in ws):
            # frase curta inteira do roteiro ("Preço.") que só foi dita ali, ouvida como outra coisa ("Por isso."):
            # fica no áudio com a legenda do roteiro, senão some a resposta da pergunta
            for k2, o in enumerate(ws):
                x2 = lacuna[min(k2, len(lacuna) - 1)]
                o.update({"manter": True, "idx": x2, "rot": True})
                if k2 >= len(lacuna) or (len(ws) > len(lacuna) and k2 > 0 and x2 == lacuna[k2 - 1]):
                    o["junta"] = True
                ditos_ate_aqui.add(x2)
            continue
        if achou:
            w, x = achou
            w["idx"] = x
            ditos_ate_aqui.add(x)
            # traz junto só as palavras em volta até esbarrar no que já foi dito em outra tomada ou numa
            # palavra largada no meio ("Você | vai comprar o novo…" -> só "Você")
            def serve(o):
                return o is w or (not re.search(r"(\.\.\.|…|[-‐])$", o["w"]) and
                                  (o["idx"] is None or o["idx"] not in ditos_ate_aqui))
            iw = ws.index(w)
            a2 = iw
            while a2 > 0 and serve(ws[a2 - 1]):
                a2 -= 1
            b2 = iw
            while b2 + 1 < len(ws) and serve(ws[b2 + 1]):
                b2 += 1
            for o in ws[a2:b2 + 1]:
                o["manter"] = True
                if o["idx"] is not None:
                    ditos_ate_aqui.add(o["idx"])

    # 3f) frase dita com outras palavras ("ela custava cerca de R$ 157.000" no lugar de "Ela custava 157 mil e 950
    #     reais"): a tomada não alinhou, mas fica sozinha entre duas partes mantidas, exatamente onde o roteiro tem
    #     um vão que ninguém disse, e traz pelo menos duas palavras dele (ou o número). Sem ela, a frase some.
    ditos_ate_aqui = {w["idx"] for w in palavras if w["manter"] and w["idx"] is not None}

    def casa(t, x):
        s0 = S[x][0]
        if t.isdigit() and s0.isdigit():
            return t == s0 or (len(t) >= 4 and t[:-3] == s0)
        return sim(t, s0) >= 0.75 and (len(t) >= 2 or t == s0)

    for c, ws in sorted(por_trecho.items(), key=lambda kv: kv[1][0]["s"]):
        if len(ws) > 12 or any(w["manter"] for w in ws) or re.search(r"(\.\.\.|…|[-‐])$", ws[-1]["w"]):
            continue
        antes = [w for w in palavras if w["manter"] and w["idx"] is not None and w["e"] <= ws[0]["s"] + 0.05]
        depois = [w for w in palavras if w["manter"] and w["idx"] is not None and w["s"] >= ws[-1]["e"] - 0.05]
        if not antes or not depois:
            continue
        a_idx = max(w["idx"] for w in antes[-6:])
        d_idx = min(w["idx"] for w in depois[:6])
        lacuna = list(range(a_idx + 1, d_idx))
        if not lacuna or len(lacuna) > 14 or any(x in ditos_ate_aqui for x in lacuna):
            continue
        if not (0.5 * len(lacuna) <= len(ws) <= 2 * len(lacuna) + 1):
            continue
        pares, usados = [], set()
        for w in ws:
            t = norm(w["w"])
            x = next((x for x in lacuna if x not in usados and casa(t, x)), None)
            if x is not None:
                pares.append((w, x))
                usados.add(x)
        fortes = [w for w, x in pares if len(norm(w["w"])) >= 3 or norm(w["w"]).isdigit()]
        if len(pares) < 2 or not fortes:
            continue
        for w in ws:
            w["manter"] = True
            w["idx"] = None
        for w, x in pares:
            w["idx"] = x
            ditos_ate_aqui.add(x)
        print(f"fala: frase dita com outras palavras mantida: \"{' '.join(w['w'] for w in ws)}\"", flush=True)

    # 3e) hesitação na tomada mantida ("só… cooolocar": palavra arrastada/esticada por cima de uma pausa):
    #     se uma tomada anterior disse a MESMA frase inteira sem hesitar, usa a frase daquela tomada.
    trocar_hesitacoes(palavras, S, validos)

    # 3g) palavra do roteiro ouvida como outra coisa no meio de uma tomada mantida ("Faróis, bicho e não!
    #     direcionais" no lugar de "faróis bi-xênon direcionais"): o vão de UMA palavra entre duas mapeadas leva a
    #     legenda do roteiro; as sobras ouvidas juntam nela
    ditos = {w["idx"] for w in palavras if w["manter"] and w["idx"] is not None}
    for ws in [sorted((w for w in palavras if w["manter"]), key=lambda w: w["s"])]:
        k = 0
        while k < len(ws):
            if not (ws[k]["manter"] and ws[k]["idx"] is None):
                k += 1
                continue
            j = k
            while j < len(ws) and ws[j]["manter"] and ws[j]["idx"] is None:
                j += 1
            a = ws[k - 1] if k > 0 else None
            b = ws[j] if j < len(ws) else None
            if a and b and b["s"] - a["e"] > 4:  # longe demais: não é a mesma frase
                a = None
            if a and b and a["idx"] is not None and b["idx"] is not None and b["idx"] - a["idx"] == 2 \
                    and a["idx"] + 1 not in ditos and j - k <= 3:
                x = a["idx"] + 1
                ws[k].update({"idx": x, "rot": True})
                for o in ws[k + 1:j]:
                    o.update({"idx": x, "junta": True})
                ditos.add(x)
            k = j

    # 4) cena de cada palavra + texto da legenda com a grafia do roteiro
    ultima_cena = 0
    mantidas = [w for w in palavras if w["manter"]]
    for k, w in enumerate(mantidas):
        if w["idx"] is not None and w["idx"] < len(S):
            w["cena"] = S[w["idx"]][1]
            if w.get("junta"):
                w["legenda"] = ""
            elif w.get("rot"):
                w["legenda"] = S[w["idx"]][2]
            else:
                pont = re.search(r"[.,:;!?…]+$", S[w["idx"]][2])
                leg = re.sub(r"[.,:;!?…]+$", "", w["w"])
                if S[w["idx"]][2][:1].islower() and leg[:1].isupper() and not leg.isupper():
                    leg = leg[0].lower() + leg[1:]  # "Pouco meses" no meio da frase do roteiro: minúscula
                w["legenda"] = leg + (pont.group(0) if pont else "")
        else:
            prox = next((o for o in mantidas[k + 1:] if o["idx"] is not None), None)
            w["cena"] = S[prox["idx"]][1] if prox and prox["c"] == w["c"] else ultima_cena
        ultima_cena = w["cena"]
    # "R" solto antes do valor falado ("R 85.990"): a legenda mostra "R$"
    for k in range(len(mantidas) - 1):
        if mantidas[k]["legenda"] in ("R", "R$") and re.match(r"\$?\d", mantidas[k + 1]["legenda"] or ""):
            mantidas[k]["legenda"] = "R$"
            mantidas[k + 1]["legenda"] = mantidas[k + 1]["legenda"].lstrip("$")
    # garante ordem de cenas não decrescente (uma palavra solta não volta para a cena anterior)
    for k in range(1, len(mantidas)):
        if mantidas[k]["cena"] < mantidas[k - 1]["cena"]:
            mantidas[k]["cena"] = mantidas[k - 1]["cena"]
    # partes do roteiro que não foram ditas em nenhuma tomada (a tela avisa)
    ditos = {w["idx"] for w in mantidas if w["idx"] is not None}
    faltando = [S[x][2] for x in range(len(S)) if x not in ditos]
    for w in palavras:
        w.pop("junta", None)
        w.pop("rot", None)
    # pontuação do roteiro que caía no meio ("bilhão. de dólares"): vai para o fim do que foi estendido
    por_i = {w["i"]: w for w in palavras}
    for w in palavras:
        k = w.get("pontua_depois")
        if k is None or not w["manter"] or k not in por_i:
            continue
        pont = re.search(r"[.,:;!?…]+$", w["legenda"])
        alvo = por_i[k]
        if pont and alvo["legenda"]:
            w["legenda"] = w["legenda"][:pont.start()]
            alvo["legenda"] = re.sub(r"[.,:;!?…]+$", "", alvo["legenda"]) + pont.group(0)

    for w in palavras:  # frase completada com palavras fora do roteiro: termina com a pontuação dele
        f = w.pop("fecha_frase", None)
        if f and w["manter"] and w.get("legenda") and not re.search(r"[.!?…]$", w["legenda"]):
            w["legenda"] = re.sub(r"[,;:]+$", "", w["legenda"]) + f
    for w in palavras:  # aparte entre parênteses no roteiro ("(lá ele)"): fala fica, parêntese sai da legenda
        if w.get("legenda"):
            w["legenda"] = re.sub(r"[()\[\]]", "", w["legenda"])
    sobras_de_tomada(palavras)
    recomecos(palavras)
    maiusculas_da_legenda(palavras, S)
    return palavras, faltando


def maiusculas_da_legenda(palavras, S):
    """Começo de frase do roteiro ("Isso se traduz…") falado depois de outra palavra ("E isso se traduz…"):
    sem maiúscula no meio da legenda. Nome próprio (maiúscula no meio da frase do roteiro) não muda."""
    ant = None
    for w in sorted(palavras, key=lambda w: w["s"]):
        if not w.get("manter") or not w.get("legenda"):
            continue
        x = w.get("idx")
        leg = w["legenda"]
        if x is not None and leg[:1].isupper() and leg[1:2].islower() and ant is not None:
            inicio_roteiro = x == 0 or re.search(r"[.!?:]$", S[x - 1][2]) or S[x - 1][1] != S[x][1]
            fim_ant = re.search(r"[.!?:…]$", ant["legenda"])
            # entre a palavra anterior e esta havia fim de frase no roteiro (palavras puladas: "Series [X e S.]"):
            # a maiúscula fica
            ai = ant.get("idx")
            pulou_fim = ai is not None and ai < x - 1 and any(re.search(r"[.!?:]$", S[k][2]) for k in range(ai, x))
            if inicio_roteiro and not fim_ant and not pulou_fim:
                w["legenda"] = leg[:1].lower() + leg[1:]
        ant = w


def recomecos(palavras):
    """Frase recomeçada que ficou inteira nas duas versões ("Segundo o Assim Saltar…" pausa "Segundo o Sensor
    Tower, a Rockstar…"): trecho mantido curto (2 a 6 palavras), sem ponto final, seguido de pausa, e a frase
    seguinte começa com as MESMAS palavras. A primeira tentativa sai."""
    ordem = [w for w in sorted(palavras, key=lambda w: w["s"]) if w.get("manter")]
    blocos, atual = [], []
    for w in ordem:
        if atual and w["s"] - atual[-1]["e"] > 0.8:
            blocos.append(atual)
            atual = []
        atual.append(w)
    if atual:
        blocos.append(atual)
    tirou = 0
    for a, b in zip(blocos, blocos[1:]):
        if not 2 <= len(a) <= 6 or len(b) < 2:
            continue
        if re.search(r"[.!?…]$", str(a[-1].get("legenda") or a[-1]["w"]).strip()):
            continue  # frase completa: repetir o começo depois pode ser de propósito
        pa, pb = [norm(w["w"]) for w in a], [norm(w["w"]) for w in b]
        mesmo_comeco = pa[0] == pb[0] and (pa[1] == pb[1] or sim(pa[1], pb[1]) >= 0.6)
        if mesmo_comeco and len(pa[0]) + len(pa[1]) >= 4:
            for w in a:
                w["manter"] = False
            tirou += 1
            print(f"fala: frase recomeçada, 1ª tentativa removida: \"{' '.join(w['w'] for w in a)}\"", flush=True)
    return tirou


def sobras_de_tomada(palavras):
    """Começo de tomada abandonada que ficou ("Toda | essa virada…" descartado | "Tudo é essa virada!"): 1 a 3
    palavras mantidas, seguidas de palavras descartadas que o narrador REPETE logo na tomada seguinte. Elas
    pertencem à tentativa que ele refez: saem, senão o áudio parece repetir ("Toda… Tudo é essa virada")."""
    ordem = sorted(palavras, key=lambda w: w["s"])
    n = len(ordem)
    i = 0
    while i < n:
        if not ordem[i].get("manter"):
            i += 1
            continue
        j = i + 1
        # o pedaço mantido termina numa palavra descartada ou numa pausa (> 0,6 s: outra frase/tomada)
        while j < n and ordem[j].get("manter") and ordem[j]["s"] - ordem[j - 1]["e"] <= 0.6:
            j += 1
        run = ordem[i:j]
        k = j
        while k < n and not ordem[k].get("manter"):
            k += 1
        desc = ordem[j:k]
        if not desc:  # terminou numa pausa, não numa descartada: segue
            i = j
            continue
        if 1 <= len(run) <= 3 and k < n and (i == 0 or run[0]["s"] - ordem[i - 1]["e"] > 0.6 or
                                             not ordem[i - 1].get("manter")):
            seguinte = [norm(w["w"]) for w in ordem[k:k + 8]]
            repetidas = [norm(w["w"]) for w in desc if norm(w["w"])]
            meu = [norm(w["w"]) for w in run]
            refeita = repetidas and sum(1 for x in repetidas if x in seguinte) >= max(1, int(len(repetidas) * 0.6))
            # a sobra é mesmo o começo daquela tomada: a retomada começa parecido ("Toda" ~ "Tudo") ou o próprio
            # pedaço foi repetido logo antes dela ("Em 2014," … "Em 2014, Dragon Age")
            cauda_desc = [norm(w["w"]) for w in desc[-len(run):]]
            repetiu_igual = cauda_desc == meu
            parecido = seguinte and sim(meu[0], seguinte[0]) >= 0.5
            if refeita and (repetiu_igual or parecido):
                for w in run:
                    w["manter"] = False
                if repetiu_igual:  # fica a versão da tomada boa, colada no resto da frase
                    for w_novo, w_velho in zip(desc[-len(run):], run):
                        w_novo.update(manter=True, cena=w_velho.get("cena"), legenda=w_velho.get("legenda") or w_novo["w"])
                print(f"fala: sobra de tomada refeita removida: \"{' '.join(w['w'] for w in run)}\"", flush=True)
        i = j

