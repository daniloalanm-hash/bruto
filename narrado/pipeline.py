"""Orquestra o Modo Narrado.

    python narrado/pipeline.py preparar <pasta_do_job>   # 1ª versão do vídeo a partir do job.json + voz
    python narrado/pipeline.py render   <pasta_do_job>   # re-render a partir do projeto.json editado na tela

Na pasta do job: job.json (vem da tela), o áudio enviado e, no re-render, o projeto.json.
Saídas na mesma pasta: final.mp4, projeto.json, cenas.jpg, status.json.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
from difflib import SequenceMatcher

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import assets  # noqa: E402
import cartoes  # noqa: E402
import fala  # noqa: E402
import render  # noqa: E402
import voz  # noqa: E402
from comum import Status, duracao, ffmpeg, gravar, ler, norm, slug  # noqa: E402

RAIZ = os.path.dirname(os.path.abspath(__file__))
RAW = os.environ.get("NARRADO_RAW", os.path.join(RAIZ, "..", ".narrado-cache", "raw"))
FONTES = os.environ.get("NARRADO_FONTES", os.path.join(RAIZ, "fontes"))
MODELO_RNN = os.environ.get("NARRADO_RNN", os.path.join(RAIZ, "modelos", "sh.rnnn"))
MODELO_WHISPER = os.environ.get("NARRADO_WHISPER", "medium")


def publicador():
    """Publica arquivos na release do job (no GitHub Actions); localmente não faz nada."""
    tag = os.environ.get("NARRADO_TAG")
    if not tag:
        return None

    def pub(*paths):
        subprocess.run(["gh", "release", "upload", tag, *paths, "--clobber"], check=True, capture_output=True)
    return pub


_EDICAO = re.compile(r"\b(director'?s cut|definitive edition|complete edition|game of the year|goty|remastered|"
                     r"remaster|enhanced|deluxe edition|deluxe|ultimate edition|gold edition|standard edition|"
                     r"edition|hd|the)\b|[™®©]", re.I)
_SEQUENCIA = re.compile(r"(?<![a-z0-9])(\d{1,2}|ii|iii|iv|v|vi|vii|viii|ix|x)(?![a-z0-9])", re.I)


def _nota_nome(nome, jogo):
    """Parecença entre o assunto da cena e o nome do jogo, sabendo que edição não importa e sequência importa:
    "Death Stranding" é o Director's Cut, não o Death Stranding 2."""
    a, b = norm(nome), norm(jogo)
    nota = SequenceMatcher(None, a, b).ratio()
    base = norm(_EDICAO.sub(" ", str(jogo)))
    if base and base == norm(_EDICAO.sub(" ", str(nome))):
        nota += 0.5
    seq_j = {s.lower() for s in _SEQUENCIA.findall(_EDICAO.sub(" ", str(jogo)))}
    seq_n = {s.lower() for s in _SEQUENCIA.findall(str(nome))}
    if seq_j != seq_n:
        nota -= 0.25  # "Death Stranding" × "Death Stranding 2"
    return nota


def chave_do_jogo(nome, jogos):
    if not nome:
        return None
    melhor = max(jogos, key=lambda j: _nota_nome(nome, j["nome"]), default=None)
    if melhor and SequenceMatcher(None, norm(nome), norm(melhor["nome"])).ratio() >= 0.5:
        return melhor["chave"]
    for j in jogos:  # "Witcher" dentro de "The Witcher 3: Wild Hunt"
        if norm(nome) in norm(j["nome"]) or norm(j["nome"]) in norm(nome):
            return j["chave"]
    return None


# aparência padrão de um vídeo novo (a tela pode mudar cada uma; o job pode trazer as preferências salvas)
ESTILO_PADRAO = {
    "jl_quadros": 8, "transicao_gancho": "pan", "titulo_estilo": "manchete", "legenda_estilo": "classico", "legenda_cor": "amarelo",
    "legenda_altura": 0.615, "sfx": True, "zoom_enfase": True, "emoji": True,
    # visual de referência (TikTok de notícia de games): janela 4:5 com fundo desfocado, legenda palavra por
    # palavra, whip pan só na troca de jogo, capa do jogo na 1ª aparição, trilha de fundo
    "enquadramento": "moldura", "transicoes_modo": "por_jogo", "musica": True, "capas": True,
    "marca_dagua": "@jogandosemplano",
    # YouTube: "corrido" = fórmula dos tops (trailer do jogo tocando com som, ficha, respiro entre itens)
    "edicao": "cortes", "respiro": 4,
}


def completar_cenas(palavras):
    """Toda palavra mantida precisa de tópico (cena): herda da vizinha mais próxima."""
    ult = None
    for w in palavras:
        if w.get("manter"):
            if w.get("cena") is None:
                w["cena"] = ult
            ult = w["cena"] if w.get("cena") is not None else ult
    prox = None
    for w in reversed(palavras):
        if w.get("manter"):
            if w.get("cena") is None:
                w["cena"] = prox if prox is not None else 0
            prox = w["cena"]
    for w in palavras:
        if w.get("manter") and not str(w.get("legenda") or "").strip():
            w["legenda"] = w["w"]


def impacto_plano(banco):
    """Nota de impacto de um trecho: movimento entre quadros, cor e duração suficiente para o gancho."""
    def nota(mid):
        m = banco[mid]
        return (m.get("mov", 0) + 1) * (1 + m.get("sat", 30) / 60) * (1 if m.get("dur", 0) >= 2 else 0.6)
    return nota


_GENERICAS = {"tom", "clancys", "the", "of", "edition", "remastered", "remaster", "mobile", "online", "game",
              "games", "definitive", "deluxe", "complete", "goty", "2", "3", "4", "ii", "iii", "iv"}


def mesma_franquia(a, b):
    """Dois nomes da mesma franquia: dividem pelo menos 2 palavras relevantes (ou 1 bem longa)."""
    pa = {w for w in re.findall(r"[a-z0-9]+", norm_txt(a)) if w not in _GENERICAS}
    pb = {w for w in re.findall(r"[a-z0-9]+", norm_txt(b)) if w not in _GENERICAS}
    comuns = pa & pb
    return len(comuns) >= 2 or any(len(w) >= 7 for w in comuns)


def norm_txt(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(s or "").lower()) if unicodedata.category(c) != "Mn").replace("'", "")


def planejar(cenas, banco, jogos, longo=False):
    """Cada cena usa material do jogo de que ela fala; cenas gerais usam o jogo principal.

    Regra do Danilo: imagem de outro jogo só aparece quando aquele jogo está sendo falado.
    """
    chaves = [chave_do_jogo(c.get("assunto"), jogos) for c in cenas]
    if longo:
        # vídeo longo (top lista, capítulos): tópico sem jogo marcado continua no jogo do tópico anterior
        # (antes caía no "principal" e aparecia jogo de outro capítulo)
        ultimo = None
        for k, ch in enumerate(chaves):
            if ch:
                ultimo = ch
            elif ultimo:
                chaves[k] = ultimo
    contagem = {}
    for ch in chaves:
        if ch:
            contagem[ch] = contagem.get(ch, 0) + 1
    principal = max(contagem, key=contagem.get) if contagem else (jogos[0]["chave"] if jogos else None)
    fila = {}
    for j in jogos:  # intercala 2 trechos de trailer : 1 imagem, sem repetir até esgotar
        # mídia de personagem citado fica reservada para o tópico que fala dele (não aparece em outro lugar)
        vs = [m for m, d in banco.items() if d["jogo"] == j["chave"] and d["tipo"] == "v" and not d.get("personagem")]
        im = [m for m, d in banco.items() if d["jogo"] == j["chave"] and d["tipo"] == "i" and not d.get("personagem")]
        seq = []
        por_imagem = 4 if len(vs) >= 3 * max(len(im), 1) else 3 if len(vs) >= 2 * max(len(im), 1) or len(vs) >= 8 else 2
        while vs or im:
            for _ in range(por_imagem):  # vídeo prende mais que imagem parada
                if vs:
                    seq.append(vs.pop(0))
            if im:
                seq.append(im.pop(0))
        fila[j["chave"]] = {"seq": seq, "pos": 0}
    # jogo com pouco material (ex.: versão de celular só com 2 screenshots) é completado com o de um jogo
    # da mesma franquia que está no vídeo (Rainbow Six Mobile ← Rainbow Six Siege). Jogo de outra
    # franquia continua nunca aparecendo fora da hora.
    for j in jogos:
        proprio = fila[j["chave"]]["seq"]
        n_vid = sum(1 for m in proprio if banco[m]["tipo"] == "v")
        if n_vid >= 2 and len(proprio) >= 6 and n_vid >= 8:
            continue
        extra = []
        for o in jogos:
            if o["chave"] != j["chave"] and mesma_franquia(j["nome"], o["nome"]):
                extra += [m for m in fila[o["chave"]]["seq"] if banco[m]["tipo"] == "v"] or fila[o["chave"]]["seq"]
        if extra and (n_vid < 2 or len(proprio) < 6):
            mix, a, b = [], list(proprio), list(extra)
            while a or b:  # 1 do próprio jogo : 2 da franquia
                if a:
                    mix.append(a.pop(0))
                for _ in range(2):
                    if b:
                        mix.append(b.pop(0))
            fila[j["chave"]]["seq"] = mix
        elif extra:
            # tem pouco vídeo e muita imagem (Death Stranding 2: 4 trechos, 10 imagens): vídeo da franquia entra
            # no lugar das imagens — vídeos do próprio jogo primeiro, imagem só de vez em quando (1 a cada 4)
            vs = [m for m in proprio if banco[m]["tipo"] == "v"]
            im = [m for m in proprio if banco[m]["tipo"] != "v"]
            outros = [m for m in extra if banco[m]["tipo"] == "v"]
            mix, k = [], 0
            while vs or outros or im:
                for _ in range(3):
                    if vs:
                        mix.append(vs.pop(0))
                    elif outros:
                        mix.append(outros.pop(0))
                if im:
                    mix.append(im.pop(0))
                k += 1
                if not vs and not outros:
                    mix += im
                    break
            fila[j["chave"]]["seq"] = mix
    materia = [m for m, d in banco.items() if d.get("jogo") == "materia"]
    if longo:
        materia = []
    for k, c in enumerate(cenas):
        ch = chaves[k] or principal
        c["jogo"] = ch
        f = fila.get(ch)
        if not f or not f["seq"]:
            c["midias"] = []
            continue
        escolha = []
        if k == 0:  # gancho: abre com o plano de trailer mais impactante (movimento + cor) do jogo
            vids = [m for m in f["seq"] if banco[m]["tipo"] == "v"]
            if vids:
                escolha.append(max(vids, key=impacto_plano(banco)))
            else:
                img = next((m for m in f["seq"] if banco[m]["tipo"] == "i"), None)
                if img:
                    escolha.append(img)
        inicio = f["pos"]
        while len(escolha) < 6:
            m = f["seq"][f["pos"] % len(f["seq"])]
            f["pos"] += 1
            if m not in escolha:
                escolha.append(m)
            if len(escolha) >= len(f["seq"]):
                break
        # o próximo tópico continua de onde este parou de verdade (≈ cortes que ele usa), e não 6 adiante:
        # com pouco material (ex.: jogo de celular com 6 imagens), cada tópico abre com uma imagem diferente
        cortes = max(1, round(len(c.get("texto", "").split()) / 2.6 / 1.7))
        f["pos"] = inicio + min(cortes, len(escolha))
        c["midias"] = escolha
    # imagens da matéria: são as que mostram a novidade. Entram como 1ª mídia dos tópicos sobre o jogo
    # principal (ou gerais), uma por tópico, sem repetir; no gancho, depois do plano de impacto.
    fila_m = list(materia)
    for k, c in enumerate(cenas):
        if not fila_m:
            break
        if (chaves[k] or principal) != principal or not c.get("midias"):
            continue
        mid = fila_m.pop(0)
        midias = c.setdefault("midias", [])
        tem_video = any(banco[m]["tipo"] == "v" for m in midias if m in banco)
        midias.insert(1 if (k == 0 and tem_video) else 0, mid)
    # tópico sem nada (jogo sem material): usa as imagens da matéria em rodízio
    if materia:
        for k, c in enumerate(cenas):
            if not c.get("midias"):
                c["midias"] = [materia[(k + i) % len(materia)] for i in range(min(3, len(materia)))]
    return cenas


# jogos de campanha (desafio/patrocínio): o vídeo mostra só esse jogo, com o material oficial da
# biblioteca_fixa.json. Chave = slug do nome.
CAMPANHAS = {"plantsonfire": "Plants on Fire"}


def jogo_de_campanha(nomes, cenas, job):
    texto = norm(" ".join([c["texto"] for c in cenas] + [str(job.get("titulo") or "")] + list(nomes)))
    for chave, nome in CAMPANHAS.items():
        if any(slug(n) == chave for n in nomes) or norm(nome) in texto:
            return nome
    return None


def garantir_assets(nomes, permitir_vazio=False, trailers=None, steam_ids=()):
    """Baixa o material de cada jogo em paralelo (rede, não CPU). trailers: {nome: máximo de trailers}."""
    from concurrent.futures import ThreadPoolExecutor
    trailers = trailers or {}

    def um(nome):
        try:
            # links da Steam da matéria: valem para o jogo principal (o 1º) ou quando há um só
            dicas = list(steam_ids) if (steam_ids and (nome == nomes[0] or len(steam_ids) == 1)) else []
            if os.environ.get("NARRADO_NICHO") == "carros":
                return assets.baixar_carro(nome, RAW, trailers.get(nome, 3))
            return assets.baixar_jogo(nome, RAW, trailers.get(nome, assets.MAX_TRAILERS), dicas)
        except Exception as e:
            print(f"aviso: falhou ao buscar '{nome}': {e}", flush=True)
            return None
    with ThreadPoolExecutor(max_workers=4) as ex:
        jogos = [j for j in ex.map(um, nomes) if j]
    if not jogos and not permitir_vazio:
        raise RuntimeError("Não encontrei material (Steam, App Store ou YouTube) para nenhum dos jogos do roteiro.")
    return jogos


BIB_TAG = "narrado-biblioteca"


def _gh_baixar(padrao, destino):
    """Baixa arquivos da release da biblioteca (gh CLI do Actions). Falha em silêncio (biblioteca é opcional)."""
    os.makedirs(destino, exist_ok=True)
    r = subprocess.run(["gh", "release", "download", BIB_TAG, "-p", padrao, "-D", destino, "--clobber"],
                       capture_output=True, text=True)
    return r.returncode == 0


_BLOQ_ARQ = ler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "biblioteca_bloqueio.json")) or {}
BIB_BLOQUEIO = set(_BLOQ_ARQ.get("itens", []))
# trecho ruim dentro de vídeo bom (DS3/DS4 no começo do vídeo do DS5): id da biblioteca -> [[início, fim] em s]
BIB_TRECHOS = {k: [tuple(x) for x in v] for k, v in (_BLOQ_ARQ.get("trechos") or {}).items()}


def tirar_trechos_bloqueados(banco):
    fora = [k for k, m in banco.items() if m.get("tipo") == "v" and any(
        a <= float(m.get("t") or 0) <= b for a, b in BIB_TRECHOS.get(
            (re.match(r"lib_([a-z0-9]+)\.", m.get("arquivo", "")) or [None, ""])[1], []))]
    for k in fora:
        print(f"trecho bloqueado (outro carro): {banco[k]['arquivo']} t={banco[k]['t']}", flush=True)
        del banco[k]


def carregar_bloqueio():
    """Junta ao bloqueio do repositório o que o Danilo tirou na tela ("Não é este carro": bloqueio.json na release
    da biblioteca). Vale para a biblioteca e para a busca no Dailymotion daqui e do atalho do Mac."""
    tmp = os.path.join(RAW, "_bib")
    if _gh_baixar("bloqueio.json", tmp):
        try:
            BIB_BLOQUEIO.update((ler(os.path.join(tmp, "bloqueio.json")) or {}).get("itens") or [])
        except Exception as e:
            print(f"aviso: bloqueio.json da biblioteca: {e}", flush=True)
    dm = {i for i in BIB_BLOQUEIO if re.fullmatch(r"x[a-z0-9]{4,10}", str(i))}
    dm |= {m.group(1) for i in BIB_BLOQUEIO for m in [re.search(r"_(x[a-z0-9]{4,10})\.[a-z0-9]+$", str(i))] if m}
    assets.DM_BLOQUEADOS.update(dm)
    if BIB_BLOQUEIO:
        print(f"bloqueados (nunca entram): {len(BIB_BLOQUEIO)} itens, {len(dm)} vídeos do Dailymotion", flush=True)


def _h264_ate_1080(path):
    """Vídeo H.264 com até 1080 de altura e pixel 4:2:0? Então dá para usar sem reconverter."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=codec_name,height,pix_fmt", "-of", "json", path], capture_output=True, text=True,
                           timeout=60)
        s = (json.loads(r.stdout).get("streams") or [{}])[0]
        return s.get("codec_name") == "h264" and 0 < int(s.get("height") or 0) <= 1080 and s.get("pix_fmt") == "yuv420p"
    except Exception:
        return False


def da_biblioteca(alvos):
    """Itens da biblioteca (mandados uma vez pela tela) dos jogos deste vídeo. Devolve entradas no formato
    dos links: {"jogo", "url"} para link e {"jogo", "arquivo"} para vídeo/imagem já pronto no RAW."""
    tmp = os.path.join(RAW, "_bib")
    itens = []
    fixa = os.path.join(os.path.dirname(os.path.abspath(__file__)), "biblioteca_fixa.json")
    if os.path.exists(fixa):
        itens += ler(fixa) or []
    if _gh_baixar("biblioteca.json", tmp):
        try:
            itens += ler(os.path.join(tmp, "biblioteca.json")) or []
        except Exception:
            pass
    saida = []
    for it in itens:
        jogo = it.get("jogo") or ""
        if norm(jogo) in NOMES_TRILHA:
            continue  # música de fundo: é tratada em garantir_trilha
        dm_it = re.search(r"_(x[a-z0-9]{4,10})\.[a-z0-9]+$", str(it.get("original") or ""))
        if it.get("id") in BIB_BLOQUEIO or it.get("original") in BIB_BLOQUEIO or (dm_it and dm_it.group(1) in BIB_BLOQUEIO):
            continue  # vídeo ruim que já entrou na biblioteca (rali no lugar do carro de rua, outra carroceria)

        def casa(a):
            if norm(jogo) == norm(a):
                return True
            if assets.e_carro(a) or assets.e_carro(jogo):  # "Citroën C4 Cactus" não é "Citroën DS5"
                return assets.carro_no_titulo(a, jogo)
            return assets.mesmo_jogo(jogo, a, 0.4) or assets.mesmo_jogo(a, jogo, 0.4)
        if not any(casa(a) for a in alvos if a):
            continue
        if it.get("tipo") == "link":
            saida.append({"jogo": jogo, "url": it["url"], "bib": it["id"]})
            continue
        nome = it.get("nome") or ""
        ext = nome.rsplit(".", 1)[-1]
        final = os.path.join(RAW, f"lib_{it['id']}." + ("mp4" if ext in ("mp4", "mov", "webm", "m4v") else "jpg"))
        if not os.path.exists(final):
            pasta_p = os.path.join(tmp, it["id"])
            if not _gh_baixar(f"{nome}.part*", pasta_p):
                print(f"aviso: não baixei {nome} da biblioteca", flush=True)
                continue
            partes = sorted(os.listdir(pasta_p))
            bruto = os.path.join(pasta_p, nome)
            with open(bruto, "wb") as f:
                for parte in partes:
                    with open(os.path.join(pasta_p, parte), "rb") as g:
                        f.write(g.read())
            try:
                if final.endswith(".mp4"):
                    if _h264_ate_1080(bruto):  # já veio pronto (atalho do Mac): copiar é instantâneo
                        ffmpeg("-i", bruto, "-t", assets.TRECHO_MAX, "-an", "-c:v", "copy", "-movflags", "+faststart", final)
                    else:
                        ffmpeg("-i", bruto, "-t", assets.TRECHO_MAX, "-an", "-vf", "scale=-2:'min(1080,ih)'",
                               "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, final)
                else:
                    ffmpeg("-i", bruto, "-frames:v", 1, "-q:v", 2, final)
            except Exception as e:
                print(f"aviso: arquivo da biblioteca {it.get('original') or nome} não abriu: {e}", flush=True)
                continue
        saida.append({"jogo": jogo, "arquivo": final, "bib": it["id"]})
        print(f"biblioteca: {jogo} ← {it.get('original') or nome}", flush=True)
    return saida


def juntar_links(jogos, links, nomes):
    """Vídeos de links colados na tela entram como trailers (os primeiros) do jogo indicado — ou do principal."""
    principal = nomes[0] if nomes else (jogos[0]["nome"] if jogos else "Vídeo")
    for i, ln in enumerate(links):
        alvo_nome = (ln.get("jogo") or principal).strip()
        info = next((j for j in jogos if assets.mesmo_jogo(alvo_nome, j["nome"], 0.4) or
                     norm(alvo_nome) == norm(j["nome"])), None)
        if info is None:
            # jogo sem material nenhum (ou só com link): cria a entrada para ele
            info = {"chave": slug(alvo_nome), "nome": alvo_nome, "appid": None, "fonte": "Link",
                    "screens": [], "trailers": []}
            jogos.append(info)
        ln["chave"] = info["chave"]
        if ln.get("arquivo"):  # item da biblioteca já baixado
            if ln["arquivo"].endswith(".jpg"):
                info["screens"].insert(0, ln["arquivo"])
                continue
            t = {"arquivo": ln["arquivo"], "nome": "biblioteca"}
        else:
            t = None
            if "rockstargames.com" in ln["url"]:
                t = assets.baixar_rockstar(ln["url"], info["chave"], RAW) or None
            if not t:
                t = assets.baixar_link_video(ln["url"], info["chave"], RAW, i)
            if not t:  # não é player de vídeo: tenta os clipes que a própria página carrega (site oficial)
                t = assets.baixar_videos_site(ln["url"], info["chave"], RAW) or None
        if t:
            # com vídeo oficial indicado por você, sai o material achado por busca (Dailymotion/YouTube)
            # (carro: inclui os _c do Dailymotion, que no servidor vêm em 288p — o HD baixado em casa substitui)
            info["trailers"] = [x for x in info["trailers"] if not re.search(r"_[dyc]\d+(_\w+)?\.mp4$", x["arquivo"])]
            for x in reversed(t if isinstance(t, list) else [t]):
                if all(x["arquivo"] != y["arquivo"] for y in info["trailers"]):
                    info["trailers"].insert(0, x)
    return [j for j in jogos if j["screens"] or j["trailers"]]


NOMES_TRILHA = {"trilha", "trilhas", "musica", "musicas", "trilha sonora"}


def garantir_trilha(projeto):
    """Música de fundo: arquivos de áudio da biblioteca com jogo "Trilha". Cada vídeo pega uma (em rodízio
    pelo id do vídeo); re-render reaproveita a mesma. Sem trilha na biblioteca, o vídeo segue sem música."""
    if "materia" not in projeto or projeto.get("musica") is False:
        return
    tri = projeto.get("trilha")
    if tri and os.path.exists(os.path.join(RAW, tri.get("arquivo", ""))):
        return
    tmp = os.path.join(RAW, "_bib")
    if not _gh_baixar("biblioteca.json", tmp):
        return
    try:
        itens = [it for it in (ler(os.path.join(tmp, "biblioteca.json")) or [])
                 if norm(it.get("jogo") or "") in NOMES_TRILHA and it.get("tipo") == "arquivo"]
    except Exception:
        return
    if not itens:
        return
    import zlib
    it = next((x for x in itens if tri and x.get("id") == tri.get("bib")), None) or \
        itens[zlib.crc32(str(projeto.get("id") or projeto.get("titulo")).encode()) % len(itens)]
    final = os.path.join(RAW, f"trilha_{it['id']}.m4a")
    if not os.path.exists(final):
        nome = it.get("nome") or ""
        pasta_p = os.path.join(tmp, it["id"])
        if not _gh_baixar(f"{nome}.part*", pasta_p):
            print(f"aviso: trilha {nome} não baixou", flush=True)
            return
        bruto = os.path.join(pasta_p, nome)
        with open(bruto, "wb") as f:
            for parte in sorted(os.listdir(pasta_p)):
                if parte.startswith(nome + ".part"):
                    with open(os.path.join(pasta_p, parte), "rb") as g:
                        f.write(g.read())
        try:
            ffmpeg("-i", bruto, "-vn", "-ac", 2, "-ar", 48000, "-af", "loudnorm=I=-16:TP=-2", "-c:a", "aac", "-b:a", "160k", final)
        except Exception as e:
            print(f"aviso: trilha {it.get('original')} não abriu: {e}", flush=True)
            return
    projeto["trilha"] = {"arquivo": os.path.basename(final), "nome": it.get("original") or nome, "bib": it["id"]}
    print(f"trilha de fundo: {projeto['trilha']['nome']}", flush=True)


def jogos_necessarios(job, cenas):
    """Só busca jogo que é assunto de algum tópico (mais o principal). Jogo só citado na lista não entra.

    Devolve (nomes, {nome: máximo de trailers}): o principal leva 3 trailers; jogo com 2+ tópicos leva 2;
    jogo de um tópico só leva 1 (análise de trailer é a parte mais lenta da preparação).
    """
    lista = [n for n in (job.get("jogos") or []) if n]
    assuntos = [c["assunto"] for c in cenas if c.get("assunto")]
    principal = lista[0] if lista else (max(set(assuntos), key=assuntos.count) if assuntos else None)
    nomes = list(dict.fromkeys([n for n in [principal] + assuntos if n]))
    if not assuntos:  # roteiro sem assuntos marcados: comportamento antigo (todos da lista)
        nomes = list(dict.fromkeys(lista))
    trailers = {}
    longo = job.get("formato") == "horizontal"  # YouTube: 5-10 min pedem muito mais material
    for n in nomes:
        q = assuntos.count(n)
        if longo:
            # cada trailer custa ~1 min de análise: top lista com 5 jogos não pode buscar 25 trailers
            trailers[n] = 5 if n == principal else (3 if q >= 3 else 2)
        else:
            # vídeo de 1 min+ tem ~40 cortes: o jogo principal precisa de material variado (sem repetir trecho)
            trailers[n] = 5 if n == principal else (2 if q >= 2 else 1)
    pulados = [n for n in lista if n not in nomes]
    if pulados:
        print(f"jogos citados sem tópico próprio (não busco material): {pulados}", flush=True)
    return nomes, trailers


def _banco_cortes(jogos, cenas, nomes, job, pasta, st, prog):
    """Banco do modo de cortes rápidos: análise dos trailers em trechos curtos sem texto + complementos."""
    banco = assets.montar_banco(jogos, os.path.join(pasta, "thumbs"), prog)
    banco = assets.segunda_rodada(jogos, banco, RAW, [c["assunto"] for c in cenas if c.get("assunto")] + nomes[:1])
    # pouco trecho de vídeo para o tamanho do roteiro = o mesmo trecho voltando várias vezes (fica chato).
    # Completa com gameplay longa (janelas espalhadas) dos jogos com mais tempo de tela.
    palavras_rot = sum(len(c["texto"].split()) for c in cenas)
    cortes_previstos = palavras_rot / 3.1 / (3.2 if job.get("formato") == "horizontal" else 1.3)
    assuntos_l = [c.get("assunto") for c in cenas if c.get("assunto")] or nomes[:1]
    for j in sorted(jogos, key=lambda x: -sum(1 for a in assuntos_l if assets.mesmo_jogo(a, x["nome"], 0.4) or norm(a) == norm(x["nome"]))):
        fatia = sum(1 for a in assuntos_l if assets.mesmo_jogo(a, j["nome"], 0.4) or norm(a) == norm(j["nome"])) / max(len(assuntos_l), 1)
        precisa = cortes_previstos * max(fatia, 0.3) * 0.8
        tem = sum(1 for m in banco.values() if m["jogo"] == j["chave"] and m["tipo"] == "v")
        if fatia < 0.2 or tem >= precisa or any("_g_" in t["arquivo"] for t in j["trailers"]):
            continue
        st.etapa(f"Buscando mais cenas de {j['nome']} (tinha {tem} trechos)", 26)
        g = assets.gameplay_longo(j["nome"], j["chave"], RAW)
        if g:
            extra = dict(j, trailers=[g], screens=[])
            banco.update(assets.montar_banco([extra], os.path.join(pasta, "thumbs"), ti0=len(j["trailers"])))
            j["trailers"].append(g)
            print(f"{j['nome']}: {tem} → {sum(1 for m in banco.values() if m['jogo'] == j['chave'] and m['tipo'] == 'v')} trechos de vídeo", flush=True)
        tem2 = sum(1 for m in banco.values() if m["jogo"] == j["chave"] and m["tipo"] == "v")
        if tem2 < precisa:
            # ainda pouco (Steam só tem 2 trailers do jogo, gameplay achada não serviu): mais trailers oficiais
            # (Dailymotion, 720p+ e canais oficiais primeiro)
            try:
                novos = [t for t in assets._dailymotion(j["nome"], j["chave"], RAW, n=3, extra=True)
                         if t["arquivo"] not in {x["arquivo"] for x in j["trailers"]}]
            except Exception as e:
                print(f"aviso: trailers extras de {j['nome']}: {e}", flush=True)
                novos = []
            if novos:
                extra = dict(j, trailers=novos, screens=[])
                banco.update(assets.montar_banco([extra], os.path.join(pasta, "thumbs"), ti0=len(j["trailers"])))
                j["trailers"] += novos
                print(f"{j['nome']}: {tem2} → {sum(1 for m in banco.values() if m['jogo'] == j['chave'] and m['tipo'] == 'v')} "
                      f"trechos de vídeo (trailers extras)", flush=True)
    return banco


def definir_nicho(nicho):
    """Games (padrão) ou carros: muda de onde vem o material e o que a análise descarta."""
    os.environ["NARRADO_NICHO"] = "carros" if nicho == "carros" else "games"
    assets.NICHO = os.environ["NARRADO_NICHO"]


def preparar(pasta, st):
    job = ler(os.path.join(pasta, "job.json"))
    definir_nicho(job.get("nicho"))
    cenas = [{"texto": c["texto"].strip(), "destaques": c.get("destaques", []), "assunto": c.get("assunto"),
              **({"emoji": c["emoji"]} if c.get("emoji") else {}),
              # "numero" presente (mesmo null) = a IA já decidiu; ausente (roteiro antigo) = detecta no texto
              **({"numero": c["numero"] if isinstance(c.get("numero"), dict) and c["numero"].get("valor") else None}
                 if "numero" in c else {}),
              **({"imagem": str(c["imagem"]).strip()} if c.get("imagem") else {}),
              **({"capitulo": str(c["capitulo"]).strip()[:80]} if c.get("capitulo") else {}),
              **({"ficha": {k: str(v)[:70] for k, v in c["ficha"].items() if v}} if isinstance(c.get("ficha"), dict) else {}),
              **({"pausa": min(max(float(c["pausa"]), 0), 20)} if str(c.get("pausa") or "").replace(".", "", 1).isdigit() and float(c["pausa"]) > 0 else {})}
             for c in job["cenas"] if c.get("texto", "").strip()]
    nomes, n_trailers = jogos_necessarios(job, cenas)
    if job.get("nicho") == "carros":
        carregar_bloqueio()
    # a transcrição da voz não depende das imagens: começa já, em paralelo com a busca e a análise dos vídeos
    # (antes esperava tudo terminar: ~18 min a mais num vídeo longo)
    transcricao = {}
    so_banco = bool(os.environ.get("NARRADO_SO_BANCO"))  # teste_visao: para depois de escolher os trechos
    if not so_banco and job.get("voz", {}).get("modo", "gravada") != "ia" and (job.get("voz") or {}).get("arquivo"):
        import threading

        def _transcrever_ja():
            if job.get("voz_base"):
                try:  # gravou só as frases que mudaram: costura na gravação anterior
                    costurada, transcricao["palavras"] = costurar_voz(pasta, job, cenas, list(nomes))
                    job["voz"]["arquivo"] = os.path.basename(costurada)
                except Exception as e:
                    transcricao["erro_costura"] = str(e)
                    print(f"ERRO: costura da voz falhou ({e})", flush=True)
                return
            try:
                dicas0 = ", ".join(dict.fromkeys(list(nomes) + (job.get("jogos") or [])))
                transcricao["palavras"] = fala.transcrever(audio_limpo(os.path.join(pasta, job["voz"]["arquivo"])),
                                                           MODELO_WHISPER, dicas0)
            except Exception as e:  # não trava: transcreve de novo no lugar de sempre
                print(f"aviso: transcrição antecipada falhou ({e}); transcrevendo depois", flush=True)
        transcricao["fio"] = threading.Thread(target=_transcrever_ja, daemon=True)
        transcricao["fio"].start()
    campanha = jogo_de_campanha(nomes, cenas, job)
    if campanha:
        # vídeo de campanha patrocinada: só o jogo da campanha aparece, nada de outro jogo nem de busca
        # (Steam/Dailymotion acham jogo parecido); o material vem dos vídeos oficiais da biblioteca fixa
        print(f"campanha {campanha}: só material oficial dele (outros jogos citados ficam fora da tela)", flush=True)
        nomes, n_trailers = [campanha], {campanha: assets.MAX_TRAILERS}
        for c in cenas:
            c["assunto"] = campanha
    corrido = job.get("formato") == "horizontal" and job.get("edicao", "corrido") == "corrido"
    if corrido:  # o trailer toca corrido: 1 basta por jogo (2 no principal), sem análise de trechos
        # jogo citado de passagem (1 tópico) não precisa de 3 trailers: análise custa ~30 s por trailer
        assuntos_c = [c.get("assunto") for c in cenas if c.get("assunto")]
        n_trailers = {n: (4 if i == 0 else 3 if assuntos_c.count(n) >= 4 else 2 if assuntos_c.count(n) >= 2 else 1)
                      for i, n in enumerate(nomes)}

    if job.get("nicho") == "carros":
        # geração certa do carro: anos da ficha do capítulo ("geracao" tem prioridade sobre o "ano" exibido)
        for c in cenas:
            fi = c.get("ficha") or {}
            faixa = assets.anos_da_ficha(fi.get("geracao") or fi.get("ano")) if c.get("assunto") and fi else None
            if faixa:
                assets.ANOS_CARRO[c["assunto"]] = faixa
            if c.get("assunto") and fi.get("carroceria"):
                assets.CARROCERIA_CARRO[c["assunto"]] = str(fi["carroceria"]).strip()
        if assets.ANOS_CARRO:
            print(f"gerações dos carros (anos aceitos nos vídeos): {assets.ANOS_CARRO}", flush=True)
        if corrido:  # vídeo de carro pede vistas variadas (interior, rodas, painel): mais vídeos por modelo
            assuntos_c = [c.get("assunto") for c in cenas if c.get("assunto")]
            n_trailers = {n: max(n_trailers.get(n, 1), 4 if assuntos_c.count(n) >= 4 else 2) for n in nomes}

    st.etapa("Buscando trailers e imagens oficiais", 5)
    assets.TEXTO_ROTEIRO = " ".join(c["texto"] for c in cenas)  # personagem/DLC citado ganha o vídeo/arte dele
    links = [x for x in (job.get("links_video") or []) if x.get("url")]
    bib = da_biblioteca(list(dict.fromkeys(nomes + [c["assunto"] for c in cenas if c.get("assunto")])))
    links += [b for b in bib if not any(b.get("url") and b["url"] == x["url"] for x in links)]
    if campanha:
        links = [x for x in links if not x.get("jogo") or norm(x["jogo"]) == norm(campanha)
                 or assets.mesmo_jogo(x["jogo"], campanha, 0.4)]
    steam_ids = [int(x) for x in ((job.get("materia") or {}).get("steam") or []) if str(x).isdigit()][:4]
    jogos = [] if campanha else garantir_assets(
        nomes, permitir_vazio=bool(job.get("imagens_materia") or links or (job.get("materia") or {}).get("titulo")),
        trailers=n_trailers, steam_ids=steam_ids)
    if links:
        st.etapa("Baixando os vídeos dos links", 12)
        jogos = juntar_links(jogos, links, nomes)

    if False and job.get("formato") == "horizontal" and nomes:
        # (desligado: a gameplay longa agora entra só quando faltar trecho — ver o complemento depois do banco)
        st.etapa("Buscando gameplay para o vídeo longo", 14)
        assuntos = [c.get("assunto") for c in cenas if c.get("assunto")]
        top = sorted(dict.fromkeys(nomes), key=lambda n: -assuntos.count(n))[:2]
        for n in top:
            j = next((x for x in jogos if assets.mesmo_jogo(n, x["nome"], 0.4) or norm(n) == norm(x["nome"])), None)
            if not j:
                continue
            g = assets.gameplay_longo(j["nome"], j["chave"], RAW)
            if g:
                j["trailers"].append(g)
    st.etapa("Escolhendo os melhores trechos dos trailers", 18)

    def prog(k, n):
        st.etapa(f"Escolhendo os melhores trechos dos trailers ({k}/{n})", 18 + int(10 * k / n))
    if corrido:
        banco = assets.banco_corrido(jogos, os.path.join(pasta, "thumbs"), prog)
        # cada jogo precisa de vídeo aproveitável para o tempo de tela dele (sem o trailer dar a volta e repetir):
        # faltando, completa com gameplay longa do Dailymotion
        for j in jogos:
            n_pal = sum(len(c["texto"].split()) for c in cenas
                        if c.get("assunto") and (assets.mesmo_jogo(c["assunto"], j["nome"], 0.4) or norm(c["assunto"]) == norm(j["nome"])))
            precisa = n_pal / 2.6 * 1.15 + 8
            tem = assets.segundos_de_video(banco, j["chave"])
            if n_pal and tem >= precisa:
                continue
            if not n_pal and tem > 0:
                continue
            st.etapa(f"Buscando mais vídeo de {j['nome']} (tinha {tem:.0f}s de {precisa:.0f}s)", 26)
            if job.get("nicho") == "carros":
                if any(t.get("nome") == "biblioteca" for t in j["trailers"]):
                    print(f"{j['nome']}: só {tem:.0f}s de vídeo HD da biblioteca — completa com fotos, "
                          f"não com Dailymotion em 288p (rode baixar_carros.py de novo para trazer mais)", flush=True)
                    continue
                extras_c = assets._dailymotion_carro(j["nome"], j["chave"], RAW, n=2, extra=True)
                if extras_c:
                    banco.update(assets.banco_corrido([dict(j, screens=[], trailers=extras_c)], os.path.join(pasta, "thumbs"),
                                                      ti0=len(j["trailers"])))
                    j["trailers"] += extras_c
                continue
            g = assets.gameplay_longo(j["nome"], j["chave"], RAW)
            if g:
                banco.update(assets.banco_corrido([dict(j, screens=[], trailers=[g])], os.path.join(pasta, "thumbs"),
                                                  ti0=len(j["trailers"])))
                j["trailers"].append(g)
                print(f"{j['nome']}: {tem:.0f}s → {assets.segundos_de_video(banco, j['chave']):.0f}s de vídeo", flush=True)
    else:
        banco = _banco_cortes(jogos, cenas, nomes, job, pasta, st, prog)
    tirar_trechos_bloqueados(banco)
    if so_banco:
        return banco
    banco.update(assets.baixar_imagens_materia(job.get("imagens_materia"), RAW))
    # fotos reais (Wikimedia Commons, licença livre) do que o tópico mostra quando não é jogo:
    # console, controle, pessoa, empresa, evento
    fotos_termo = {}
    empresa = re.compile(r"(games|studios?|entertainment|interactive|software|publishing|corporation|inc\.?|ltd|"
                         r"project|company)$|^(sega|sony|microsoft|nintendo|capcom|konami|ubisoft|electronic arts|ea|"
                         r"bandai namco|square enix|bethesda|activision|blizzard|rockstar|valve|epic games|"
                         r"20th century (fox|studios)|warner bros\.?|disney|netflix)$", re.I)
    for termo in dict.fromkeys(c["imagem"] for c in cenas if c.get("imagem")):
        texto_t = " ".join(c["texto"] for c in cenas if c.get("imagem") == termo)
        if empresa.search(str(termo).strip()) and not assets.console_do_termo(termo, texto_t):
            print(f"foto de empresa '{termo}' ignorada (vira foto aleatória)", flush=True)
            continue
        try:
            texto_t = " ".join(c["texto"] for c in cenas if c.get("imagem") == termo)
            achadas = assets.imagens_commons(termo, RAW, n=2, texto=texto_t)
        except Exception as e:
            print(f"aviso: Commons '{termo}': {e}", flush=True)
            achadas = []
        fotos_termo[termo] = []
        for ent in achadas:
            mid = os.path.splitext(ent["arquivo"])[0]
            banco[mid] = ent
            fotos_termo[termo].append(mid)
    sprite = assets.sprite(banco, RAW, os.path.join(pasta, "cenas.jpg"))
    assuntos = {c["assunto"] for c in cenas if c.get("assunto")} | set(nomes[:1])
    sem_video = sorted(a for a in assuntos if not any(
        m["tipo"] == "v" and m["jogo"] == (chave_do_jogo(a, jogos) or "") for m in banco.values()))

    modo = job.get("voz", {}).get("modo", "gravada")
    if modo == "ia":
        st.etapa("Gerando a narração por IA", 30)
        texto = " ".join(c["texto"] for c in cenas)
        audio = os.path.join(pasta, "voz_ia.mp3")
        palavras = fala.voz_ia(texto, audio, job.get("voz", {}).get("voz_ia") or "pt-BR-AntonioNeural")
    else:
        audio = os.path.join(pasta, job["voz"]["arquivo"])
        st.etapa("Transcrevendo a sua gravação", 30)
        if transcricao.get("fio"):
            transcricao["fio"].join()
        palavras = transcricao.get("palavras")
        if transcricao.get("erro_costura"):
            raise RuntimeError(f"Não consegui juntar as frases novas à gravação anterior: {transcricao['erro_costura']}")
        audio = os.path.join(pasta, job["voz"]["arquivo"])
        if palavras is None:
            dicas = ", ".join(dict.fromkeys([j["nome"] for j in jogos] + (job.get("jogos") or [])))
            palavras = fala.transcrever(audio_limpo(audio), MODELO_WHISPER, dicas)
    st.etapa("Cortando erros e repetições", 55)
    palavras, faltando = fala.editar(palavras, cenas, [j["nome"] for j in jogos])
    if modo == "ia":
        # voz de IA lê exatamente o roteiro: tudo fica; palavra que o alinhamento deixou sem tópico
        # herda o tópico da anterior (ou da seguinte, no começo)
        for w in palavras:
            w["manter"] = True
        completar_cenas(palavras)

    # personagens citados em cada tópico (com vídeo/arte própria no banco): o render mostra ELE quando é falado
    nomes_p = sorted({m["personagem"] for m in banco.values() if m.get("personagem")})
    for c in cenas:
        ps = [n for n in nomes_p if assets.citado(n, c["texto"])]
        if ps:
            c["personagens"] = ps
    cenas = planejar(cenas, banco, jogos, longo=job.get("formato") == "horizontal")
    for c in cenas:
        fotos = fotos_termo.get(c.get("imagem")) or []
        if fotos:
            # UMA foto, só no instante em que o termo é falado (o render ancora); o resto do tópico é do jogo
            c["fotos"] = fotos[:1]
    projeto = {
        "versao": 1, "id": job.get("id"), "titulo": job.get("titulo", ""), "fonte": job.get("fonte", ""),
        "materia": job.get("materia") or {},
        "formato": "horizontal" if job.get("formato") == "horizontal" else "vertical",
        "voz": {"modo": modo, "arquivo": os.path.basename(audio), "reducao_ruido": "auto"},
        "jogos": [{"chave": j["chave"], "nome": j["nome"], "appid": j["appid"]} for j in jogos],
        "nomes_busca": nomes, "trailers_busca": n_trailers, "links_video": links, "sem_video": sem_video, "cenas": cenas, "palavras": palavras, "faltando": faltando,
        "banco": banco, "sprite": sprite,
        # aparência (a tela permite mudar e re-renderizar)
        "titulo_tela": (job.get("titulo_tela") or "").strip(), "titulo_gancho": bool(job.get("titulo_tela")),
        "post": job.get("post") or {},
        "thumbs": job.get("thumbs") or [],
        **{k: job[k] for k in ESTILO_PADRAO if k in job},
        # carros: só os cartões de número do roteiro (com rótulo conferido); os automáticos da fala erraram
        # rótulo ("138.900 na tabela FIPE" era o preço de lançamento) e liam o nome "3008" como número
        **({"nicho": "carros", "som_original": False, "cama_clima": job.get("cama_clima") or "suave",
            "graficos_auto": False,
            "canal": job.get("canal") or ""} if job.get("nicho") == "carros" else {}),
    }
    if projeto["formato"] == "horizontal":
        # YouTube: sem legenda queimada por padrão (legenda na tela em português pode limitar a entrega fora
        # do Brasil; o YouTube gera a dele) — dá para ligar no editor
        projeto["legenda_estilo"] = job.get("legenda_estilo") if job.get("legenda_estilo") == "nenhuma" or \
            job.get("legenda_youtube") else "nenhuma"
        projeto["zoom_enfase"] = False
    if corrido:
        projeto.update(edicao="corrido", musica=job.get("musica", False) is True, zoom_enfase=False,
                       legenda_estilo=job.get("legenda_estilo") or "nenhuma")
    for k, v in ESTILO_PADRAO.items():
        projeto.setdefault(k, v)
    finalizar(pasta, projeto, audio, st, 62)


def _parecido(a, b):
    from difflib import SequenceMatcher
    import unicodedata

    def toks(t):
        t = unicodedata.normalize("NFD", str(t).lower())
        return re.findall(r"[a-z0-9]+", "".join(ch for ch in t if not unicodedata.combining(ch)))
    na, nb = toks(a), toks(b)
    return SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0


def _cortar_janelas(dados, sr, q, palavras, janelas):
    """Tira do áudio (bytes PCM) e das palavras os intervalos [a, b] dados; o que vem depois anda para trás."""
    janelas = sorted(janelas)
    pedacos, pos, saida = [], 0.0, []
    for a, b in janelas + [(len(dados) / q / sr, None)]:
        pedacos.append(dados[int(pos * sr) * q:int(a * sr) * q])
        pos = b if b is not None else pos
    def novo_t(t):
        tira = sum(min(b, t) - a for a, b in janelas if a < t)
        return t - tira
    for w in palavras:
        if any(a <= w["s"] < b for a, b in janelas):
            continue
        saida.append(dict(w, s=round(novo_t(w["s"]), 3), e=round(novo_t(w["e"]), 3)))
    return b"".join(pedacos), saida


def costurar_voz(pasta, job, cenas, nomes):
    """Roteiro revisado depois de gravado: a gravação nova tem só as frases que mudaram ("voz_base" = release da
    gravação anterior). 1) Da gravação anterior sai o que o roteiro novo não tem mais (capítulo removido) — senão
    "ninguém precisa saber" do capítulo apagado roubava o "precisa saber" da abertura. 2) Cada tomada nova entra
    logo depois do ponto em que aquele tópico foi dito: a regra "vale a última vez que a frase foi dita" escolhe a
    nova e a ordem fica certa. Devolve (áudio costurado, palavras com tempo); o resto segue como gravação normal."""
    import copy
    import wave
    base = job["voz_base"]
    pb = os.path.join(pasta, "_base")
    os.makedirs(pb, exist_ok=True)
    r = subprocess.run(["gh", "release", "download", base, "-D", pb, "--clobber", "-p", "job.json", "-p", "projeto.json",
                        "-p", "voz.part*"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"não achei a gravação anterior ({base}): {r.stderr[-200:]}")
    bjob, bproj = ler(os.path.join(pb, "job.json")), ler(os.path.join(pb, "projeto.json"))
    bvoz = os.path.join(pb, bjob["voz"]["arquivo"])
    with open(bvoz, "wb") as f:
        for parte in sorted(x for x in os.listdir(pb) if x.startswith("voz.part")):
            with open(os.path.join(pb, parte), "rb") as g:
                f.write(g.read())
    wav_b = audio_limpo(bvoz)
    wav_n = audio_limpo(os.path.join(pasta, job["voz"]["arquivo"]))
    with wave.open(wav_b) as a, wave.open(wav_n) as b:
        sr, larg, can = a.getframerate(), a.getsampwidth(), a.getnchannels()
        if (b.getframerate(), b.getsampwidth(), b.getnchannels()) != (sr, larg, can):
            raise RuntimeError("gravações em formatos diferentes")
        dados_a, dados_b = a.readframes(a.getnframes()), b.readframes(b.getnframes())
    q = larg * can
    # 1) tópicos da gravação anterior que não existem mais no roteiro novo: sai o trecho inteiro (com as tomadas
    #    erradas no meio), de depois do último tópico que ficou até antes do próximo que ficou
    velhas = bproj.get("cenas") or []
    some = {i for i, c in enumerate(velhas) if max((_parecido(c.get("texto", ""), n["texto"]) for n in cenas), default=0) < 0.5}
    mantidas = sorted((w for w in bproj["palavras"] if w.get("manter") and w.get("cena") is not None), key=lambda w: w["s"])
    janelas, ini = [], None
    for k, w in enumerate(mantidas):
        if w["cena"] in some:
            if ini is None:
                ini = (mantidas[k - 1]["e"] + 0.05) if k else 0.0
        elif ini is not None:
            janelas.append((ini, w["s"] - 0.05))
            ini = None
    if ini is not None:
        janelas.append((ini, len(dados_a) / q / sr))
    base_raw = [{k: w[k] for k in ("w", "s", "e", "c") if k in w} for w in sorted(bproj["palavras"], key=lambda w: w["s"])]
    if janelas:
        dados_a, base_raw = _cortar_janelas(dados_a, sr, q, base_raw, janelas)
        print(f"costura: saíram da gravação anterior {len(some)} tópicos que não estão mais no roteiro "
              f"({sum(b - a for a, b in janelas):.0f}s em {len(janelas)} trecho(s))", flush=True)
    # 2) cada tomada nova: tópico pelo texto (a tomada sozinha não tem a sequência do roteiro para alinhar)
    dicas = ", ".join(dict.fromkeys(list(nomes) + (job.get("jogos") or [])))
    novas = fala.transcrever(wav_n, MODELO_WHISPER, dicas)
    ed_b, _ = fala.editar(copy.deepcopy(base_raw), cenas, nomes)
    fim_cena = {}
    for w in ed_b:
        if w.get("manter") and w.get("cena") is not None:
            fim_cena[w["cena"]] = max(fim_cena.get(w["cena"], 0.0), w["e"])
    tomadas = {}
    for w in novas:
        t = tomadas.setdefault(w["c"], {"s": w["s"], "e": w["e"], "ws": []})
        t["s"], t["e"] = min(t["s"], w["s"]), max(t["e"], w["e"])
        t["ws"].append(w)
    insercoes = []
    for c, t in tomadas.items():
        texto = " ".join(w["w"] for w in t["ws"])
        notas = [_parecido(texto, x["texto"]) for x in cenas]
        k = max(range(len(cenas)), key=lambda i: notas[i]) if cenas else 0
        if not cenas or notas[k] < 0.4 or len(t["ws"]) < 3:
            print(f"costura: tomada nova \"{texto[:60]}\" não casou com nenhum tópico (fica de fora)", flush=True)
            continue
        antes = [e for kk, e in fim_cena.items() if kk <= k]
        ponto = (fim_cena.get(k) if k in fim_cena else (max(antes) if antes else 0.0)) + 0.05
        insercoes.append((ponto, max(0.0, t["s"] - 0.15), t["e"] + 0.30, c, k, texto))
    insercoes.sort()
    silencio = b"\x00" * (int(0.45 * sr) * q)
    pedacos, pos, desloc, palavras = [], 0.0, 0.0, []
    base_ord = sorted(base_raw, key=lambda w: w["s"])
    bi = 0
    for ponto, ts, te, c, k, texto in insercoes + [(1e12, 0, 0, None, None, "")]:
        corte = min(ponto, len(dados_a) / q / sr)
        pedacos.append(dados_a[int(pos * sr) * q:int(corte * sr) * q])
        while bi < len(base_ord) and base_ord[bi]["s"] < corte:
            w = dict(base_ord[bi])
            w["s"], w["e"] = round(w["s"] + desloc, 3), round(w["e"] + desloc, 3)
            palavras.append(w)
            bi += 1
        if c is None:
            break
        ini = corte + desloc + 0.45
        pedacos += [silencio, dados_b[int(ts * sr) * q:int(te * sr) * q], silencio]
        for w in tomadas[c]["ws"]:
            palavras.append({"w": w["w"], "s": round(ini + w["s"] - ts, 3), "e": round(ini + w["e"] - ts, 3),
                             "c": 100000 + int(c)})
        desloc += 0.9 + (te - ts)
        pos = corte
        print(f"costura: tópico {k + 1} ganhou a frase nova em {corte:.1f}s (\"{texto[:70]}\")", flush=True)
    destino = os.path.join(pasta, "voz_costurada.wav")
    with wave.open(destino, "wb") as o:
        o.setnchannels(can)
        o.setsampwidth(larg)
        o.setframerate(sr)
        o.writeframes(b"".join(pedacos))
    # guardada na release: o "Aplicar ajustes" (re-render) refaz a voz a partir dela, não da gravação parcial
    flac = os.path.join(pasta, "voz_costurada.flac")
    ffmpeg("-i", destino, "-c:a", "flac", flac)
    pub = publicador()
    if pub:
        pub(flac)
    return flac, sorted(palavras, key=lambda w: w["s"])


def audio_limpo(audio):
    """Converte a gravação para WAV PCM antes de tudo.

    A gravação feita no navegador (WebM/Opus do MediaRecorder) não tem índice nem duração no cabeçalho;
    cortes e detecção de silêncio direto nela saem desalinhados (trechos sobrepostos, palavras duplicadas).
    """
    destino = os.path.splitext(audio)[0] + ".src.wav"
    if not os.path.exists(destino) or os.path.getmtime(destino) < os.path.getmtime(audio):
        ffmpeg("-i", audio, "-vn", "-ac", 1, "-ar", 48000, "-c:a", "pcm_s16le", destino)
    return destino


def so_legenda(pasta, st):
    """Ajuste que só mexe na legenda/chamada/emojis: reaproveita o vídeo limpo do último render."""
    projeto = ler(os.path.join(pasta, "projeto.json"))
    limpo = os.path.join(pasta, "limpo.mp4")
    if not os.path.exists(limpo) and projeto.get("formato") == "horizontal":
        return rerender(pasta, st)  # YouTube renderiza numa passada só (sem limpo): ajuste refaz tudo
    if not os.path.exists(limpo):
        raise RuntimeError("Este vídeo ainda não tem a versão sem legenda guardada. Use “Aplicar ajustes” "
                           "completo uma vez (os próximos ajustes de legenda ficam rápidos).")
    completar_cenas(sorted(projeto["palavras"], key=lambda w: w["s"]))
    st.etapa("Atualizando só a legenda", 30)
    render.legendar(projeto, limpo, os.path.join(pasta, "trab"), os.path.join(pasta, "final.mp4"), FONTES)
    projeto["versao"] = int(projeto.get("versao", 1)) + 1
    gravar(os.path.join(pasta, "projeto.json"), projeto)
    pub = publicador()
    if pub:
        st.etapa("Publicando o vídeo", 90)
        pub(os.path.join(pasta, "final.mp4"), os.path.join(pasta, "projeto.json"))
    st.pronto({"versao": projeto["versao"], "duracao": projeto.get("duracao")})


def aplicar_ajustes(projeto):
    """Ajustes pontuais feitos pelo Claude a pedido do Danilo (narrado/ajustes/<tag>.json no repositório):
    campos por tópico, ex.: {"cenas": {"14": {"pausa": 10}}}. Valem uma vez: ficam gravados no projeto."""
    tag = os.environ.get("NARRADO_TAG") or ""
    arq = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ajustes", f"{tag}.json")
    if not tag or not os.path.exists(arq):
        return
    aj = ler(arq) or {}
    feitos = projeto.setdefault("ajustes_aplicados", [])
    marca = aj.get("id") or os.path.getmtime(arq)
    if marca in feitos:
        return
    projeto.update(aj.get("projeto") or {})
    if aj.get("remover_arquivos"):  # material ruim (ex.: gameplay que era review com gente na câmera)
        import fnmatch
        fora = {k for k, m in projeto["banco"].items()
                if any(fnmatch.fnmatch(m.get("arquivo", ""), pad) for pad in aj["remover_arquivos"])}
        for k in fora:
            projeto["banco"].pop(k, None)
        for c in projeto["cenas"]:
            if c.get("midias"):
                c["midias"] = [m for m in c["midias"] if m not in fora]
        print(f"ajustes: {len(fora)} mídias removidas", flush=True)
    if aj.get("refazer_fala"):
        # refaz cortes e legenda a partir da transcrição guardada (correções do alinhamento valem para o vídeo)
        bruto = [{k: w[k] for k in ("w", "s", "e", "c") if k in w} for w in sorted(projeto["palavras"], key=lambda w: w["s"])]
        nomes = [j.get("nome") for j in projeto.get("jogos") or [] if isinstance(j, dict)] or projeto.get("nomes_busca") or []
        projeto["palavras"], projeto["faltando"] = fala.editar(bruto, projeto["cenas"], nomes)
        if (projeto.get("voz") or {}).get("modo") == "ia":
            for w in projeto["palavras"]:
                w["manter"] = True
            completar_cenas(projeto["palavras"])
        print("ajustes: fala refeita (cortes e legenda)", flush=True)
    if aj.get("replanejar"):
        # refaz a escolha de mídias de cada tópico com as regras novas (cartões do próprio vídeo continuam)
        cart = {k: [m for m in c.get("midias") or [] if str(m).startswith("cartao_")] for k, c in enumerate(projeto["cenas"])}
        for c in projeto["cenas"]:
            c.pop("midias", None)
        projeto["cenas"] = planejar(projeto["cenas"], projeto["banco"], projeto.get("jogos") or [],
                                    longo=projeto.get("formato") == "horizontal")
        for k, c in enumerate(projeto["cenas"]):
            c["midias"] = cart.get(k, []) + [m for m in c.get("midias") or [] if m not in cart.get(k, [])]
        print("ajustes: mídias dos tópicos replanejadas", flush=True)
    if aj.get("limpar_sobras"):
        fala.sobras_de_tomada(projeto["palavras"])
        fala.recomecos(projeto["palavras"])
    for k, campos in (aj.get("cenas") or {}).items():
        if str(k).isdigit() and int(k) < len(projeto["cenas"]):
            projeto["cenas"][int(k)].update(campos)
    feitos.append(marca)
    print(f"ajustes aplicados: {aj}", flush=True)


def so_thumbs(pasta, st):
    """Só as thumbnails (rápido): refaz as 3 a partir do material do vídeo e publica com o projeto."""
    projeto = ler(os.path.join(pasta, "projeto.json"))
    aplicar_ajustes(projeto)
    st.etapa("Preparando o material", 5)
    garantir_material(projeto)
    import thumbs
    # pedido do app ("gerar outra" / texto novo numa thumb só): thumb_pedido.json = {n, vez, texto?, destaque?, manter_imagem?}
    pedido = ler(os.path.join(pasta, "thumb_pedido.json")) if os.path.exists(os.path.join(pasta, "thumb_pedido.json")) else None
    if pedido and pedido.get("vez") != projeto.get("thumb_pedido_feito") and str(pedido.get("n")) in ("1", "2", "3"):
        n = int(pedido["n"])
        st.etapa(f"Gerando a thumbnail {n}", 50)
        if str(pedido.get("texto") or "").strip():
            tx = thumbs.textos(projeto)
            tx[n - 1] = {"texto": str(pedido["texto"]).strip()[:40].upper(),
                         "destaque": str(pedido.get("destaque") or "").strip().upper()}
            projeto["thumbs"] = tx
        atuais = (projeto.get("thumbs_imgs") or {}).get(str(n)) or []
        hist = projeto.setdefault("thumbs_hist", {}).setdefault(str(n), [])
        manter = bool(pedido.get("manter_imagem"))
        if not manter:
            hist += [a for a in atuais if a not in hist]
        arqs = thumbs.gerar(projeto, RAW, FONTES, pasta, so=n, evitar=hist, rodada=pedido.get("vez") or 0,
                            fixar=atuais if manter else ())
        projeto["thumb_pedido_feito"] = pedido.get("vez")
        print(f"thumb {n} refeita ({'mesma imagem, texto novo' if manter else 'imagem nova'}): "
              f"{(projeto.get('thumbs_imgs') or {}).get(str(n))}", flush=True)
    else:
        st.etapa("Gerando as thumbnails", 50)
        arqs = thumbs.gerar(projeto, RAW, FONTES, pasta)
    if not pedido:
        projeto["thumbs_arquivos"] = [os.path.basename(x) for x in arqs]
    gravar(os.path.join(pasta, "projeto.json"), projeto)
    pub = publicador()
    if pub and arqs:
        pub(os.path.join(pasta, "projeto.json"), *arqs)
    st.pronto({"versao": projeto.get("versao"), "duracao": projeto.get("duracao")})


def rerender(pasta, st):
    projeto = ler(os.path.join(pasta, "projeto.json"))
    definir_nicho(projeto.get("nicho"))
    aplicar_ajustes(projeto)
    st.etapa("Preparando o material", 5)
    garantir_material(projeto)
    projeto["versao"] = int(projeto.get("versao", 1)) + 1
    audio = os.path.join(pasta, projeto["voz"]["arquivo"])
    if not os.path.exists(audio) and os.environ.get("NARRADO_TAG"):  # voz costurada (frases regravadas) fica na release
        subprocess.run(["gh", "release", "download", os.environ["NARRADO_TAG"], "-p", os.path.basename(audio), "-D", pasta,
                        "--clobber"], capture_output=True)
    finalizar(pasta, projeto, audio, st, 20)


def garantir_material(projeto):
    """Material do banco que não está no cache do servidor: baixa de novo (Steam, links, biblioteca, Commons)."""
    falta = [m for m in projeto["banco"].values() if not os.path.exists(os.path.join(RAW, m["arquivo"]))]
    # YouTube usa o som do trailer (pausa com o jogo, modo corrido): trailer antigo do cache veio sem som
    sem_som = projeto.get("formato") == "horizontal" and any(
        m["tipo"] == "v" and m.get("jogo") not in ("materia", "proprio") and os.path.exists(os.path.join(RAW, m["arquivo"]))
        and not assets.tem_audio(os.path.join(RAW, m["arquivo"])) for m in projeto["banco"].values())
    if sem_som:
        print("trailers do cache sem som: baixando de novo com o áudio", flush=True)
    if sem_som or any(m.get("jogo") not in ("materia", "proprio") for m in falta):
        garantir_assets(projeto.get("nomes_busca") or [j["nome"] for j in projeto["jogos"]], permitir_vazio=True,
                        trailers=projeto.get("trailers_busca"))
    for i, ln in enumerate(projeto.get("links_video") or []):
        if ln.get("chave") and ln.get("url"):
            assets.baixar_link_video(ln["url"], ln["chave"], RAW, i)  # já baixado: não faz nada
    if projeto.get("formato") == "horizontal" and projeto.get("quadros_checados") != 5:
        # projeto de antes da checagem de tarja/logo de site: confere cada vídeo do banco uma vez
        infos = {}
        for m in projeto["banco"].values():
            arq = os.path.join(RAW, m.get("arquivo", ""))
            if m["tipo"] == "v" and m.get("corrido") and os.path.exists(arq):
                if arq not in infos:
                    try:
                        infos[arq] = assets.checar_marca(arq) or {}
                    except Exception as e:
                        print(f"aviso: checagem dos quadros falhou: {e}", flush=True)
                        infos[arq] = {}
                for k in ("marca", "area"):
                    m.pop(k, None)
                    if infos[arq].get(k):
                        m[k] = infos[arq][k]
        projeto["quadros_checados"] = 5
    if any(m["arquivo"].startswith("lib_") for m in falta):
        da_biblioteca(projeto.get("nomes_busca") or [j["nome"] for j in projeto["jogos"]])
    for m in falta:
        if m.get("jogo") == "commons":
            try:
                assets.baixar_commons(m, RAW)
            except Exception as e:
                print(f"aviso: foto do Commons não baixou de novo: {e}", flush=True)
    urls = [m["url"] for m in falta if m.get("jogo") == "materia" and m.get("url")]
    if urls:
        assets.baixar_imagens_materia(urls, RAW)


def integrar_proprias(pasta, projeto):
    """Imagens/clipes enviados pela tela (job/proprias/) entram no banco e na cena escolhida."""
    import shutil
    novas = False
    for item in projeto.get("proprias", []):
        mid = f"proprio_{item['id']}"
        orig = os.path.join(pasta, "proprias", item["arquivo"])
        destino = os.path.join(RAW, item["arquivo"])
        if not os.path.exists(destino):
            if not os.path.exists(orig):
                print(f"aviso: mídia enviada {item['arquivo']} não chegou")
                continue
            os.makedirs(RAW, exist_ok=True)
            shutil.copy(orig, destino)
        if mid not in projeto["banco"]:
            ent = {"tipo": item.get("tipo", "i"), "jogo": "proprio", "arquivo": item["arquivo"], "proprio": True,
                   "nome": item.get("nome", "")}
            if ent["tipo"] == "v":
                ent.update({"t": 0.0, "dur": round(duracao(destino), 2)})
            projeto["banco"][mid] = ent
            novas = True
        cena = item.get("cena")
        if isinstance(cena, int) and 0 <= cena < len(projeto["cenas"]) and not item.get("aplicada"):
            midias = projeto["cenas"][cena].setdefault("midias", [])
            if mid not in midias:
                midias.insert(0, mid)
            item["aplicada"] = True
    if novas or not os.path.exists(os.path.join(pasta, "cenas.jpg")):
        try:
            projeto["sprite"] = assets.sprite(projeto["banco"], RAW, os.path.join(pasta, "cenas.jpg"))
        except Exception as e:
            print(f"aviso: miniaturas não atualizadas: {e}")


def voz_previa(audio, pasta):
    """MP3 leve da gravação inteira: a tela usa para a prévia instantânea (corta as falas no navegador)."""
    destino = os.path.join(pasta, "voz_previa.mp3")
    ffmpeg("-i", audio, "-ac", 1, "-ar", 24000, "-c:a", "libmp3lame", "-b:a", "48k", destino)
    return destino


def finalizar(pasta, projeto, audio, st, p0):
    completar_cenas(sorted(projeto["palavras"], key=lambda w: w["s"]))
    integrar_proprias(pasta, projeto)
    render.definir_formato(projeto)  # cartões e render no tamanho certo (9:16 ou 16:9)
    try:
        garantir_trilha(projeto)
    except Exception as e:
        print(f"aviso: trilha de fundo: {e}", flush=True)
    try:
        if cartoes.aplicar(projeto, RAW, FONTES, os.path.join(pasta, "trab")):
            projeto["sprite"] = assets.sprite(projeto["banco"], RAW, os.path.join(pasta, "cenas.jpg"))
    except Exception as e:
        print(f"aviso: cartões não gerados: {e}", flush=True)
    st.etapa("Tratando a voz", p0)
    escolha = projeto["voz"].get("reducao_ruido", "auto")
    forcar = None if escolha == "auto" else escolha == "sim"
    wav = os.path.join(pasta, "voz_final.wav")
    # YouTube (horizontal): respiro de ~0,35 s entre frases; vertical segue no ritmo corrido de vídeo curto
    pausa = 0.35 if projeto.get("formato") == "horizontal" else None
    info = voz.montar(audio_limpo(audio), projeto["palavras"], wav, MODELO_RNN, projeto["voz"]["modo"], forcar, pausa)
    projeto["duracao_voz"] = info["duracao"]
    projeto["voz"].update({"ruido_db": info["ruido_db"], "reducao_aplicada": info["reducao_ruido"]})
    projeto["avisos_voz"] = info.get("avisos") or []

    st.etapa("Montando cenas, transições e legenda", p0 + 8)
    faixa = 100 - (p0 + 8) - 6

    def prog(i, n):
        st.etapa(f"Montando cenas ({i}/{n})", p0 + 8 + int(faixa * i / n))
    usados, total = render.renderizar(projeto, projeto["banco"], RAW, wav, pasta, os.path.join(pasta, "final.mp4"),
                                      FONTES, prog)
    projeto["timeline"] = usados
    projeto["duracao"] = round(total, 2)
    thumbs_arq = []
    if projeto.get("formato") == "horizontal":
        st.etapa("Gerando as thumbnails", 96)
        try:
            import thumbs
            thumbs_arq = thumbs.gerar(projeto, RAW, FONTES, pasta)
            projeto["thumbs_arquivos"] = [os.path.basename(x) for x in thumbs_arq]
        except Exception as e:
            print(f"aviso: thumbnails não geradas: {e}", flush=True)
    gravar(os.path.join(pasta, "projeto.json"), projeto)
    pub = publicador()
    if pub:
        st.etapa("Publicando o vídeo", 97)
        try:
            voz_previa(audio_limpo(audio), pasta)
        except Exception as e:
            print(f"aviso: prévia de voz não gerada: {e}")
        arquivos = [os.path.join(pasta, x) for x in ("final.mp4", "projeto.json", "cenas.jpg", "voz_ia.mp3",
                                                     "voz_previa.mp3", "limpo.mp4")
                    if os.path.exists(os.path.join(pasta, x))] + thumbs_arq
        pub(*arquivos)
        if not os.path.exists(os.path.join(pasta, "limpo.mp4")) and os.environ.get("NARRADO_TAG"):
            # render numa passada (YouTube): o limpo antigo da release ficaria velho para o ajuste de legenda
            subprocess.run(["gh", "release", "delete-asset", os.environ["NARRADO_TAG"], "limpo.mp4", "-y"],
                           capture_output=True)
    st.pronto({"versao": projeto["versao"], "duracao": projeto["duracao"]})


def teste_transcricao(pasta, st):
    """Diagnóstico: transcreve a gravação de 3 jeitos e publica os resultados (não mexe no vídeo)."""
    import time as _t
    from faster_whisper import WhisperModel
    job = ler(os.path.join(pasta, "job.json"))
    audio = audio_limpo(os.path.join(pasta, job["voz"]["arquivo"]))
    dicas = ", ".join(job.get("jogos") or [])
    model = WhisperModel(MODELO_WHISPER, device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
    pub = publicador()
    for modo in ("paralelo", "isolado"):
        t0 = _t.time()
        pal = fala.transcrever(audio, MODELO_WHISPER, dicas, modo=modo, model=None if modo == "paralelo" else model)
        destino = os.path.join(pasta, f"teste_{modo}.json")
        gravar(destino, {"segundos": round(_t.time() - t0, 1), "palavras": pal})
        print(f"teste {modo}: {_t.time() - t0:.0f}s", flush=True)
        if pub:
            pub(destino)


TESTE_LINKS = ["https://www.rockstargames.com/videos/rkoCtr1r", "https://www.rockstargames.com/videos/video/rkoCtr1r"]


def teste_fontes(pasta, st):
    """Diagnóstico: o que o Dailymotion tem do jogo (gameplay longa e vídeos curtos)."""
    import io
    import contextlib
    import urllib.parse
    rel, buf = {}, io.StringIO()
    for termo in ("Car Parking Multiplayer 2", "Car Parking Multiplayer 2 gameplay", "CPM 2 gameplay", "Car Parking Multiplayer 2 PC"):
        try:
            d = json.loads(assets._get("https://api.dailymotion.com/videos?" + urllib.parse.urlencode(
                {"search": termo, "fields": "id,title,duration", "limit": 15})))
            rel[termo] = [f"{v['title']} ({v['duration']}s)" for v in d.get("list", [])]
        except Exception as e:
            rel[termo] = str(e)
    with contextlib.redirect_stdout(buf):
        rel["gameplay_longo"] = assets.gameplay_longo("Car Parking Multiplayer 2", "teste_cpm", RAW)
        rel["curtos"] = assets._dailymotion("Car Parking Multiplayer 2", "teste_cpm", RAW, n=3)
    rel["log"] = buf.getvalue()[-3000:]
    destino = os.path.join(pasta, "teste_fontes.json")
    gravar(destino, rel)
    pub = publicador()
    if pub:
        pub(destino)

TESTE_REF = "https://www.youtube.com/watch?v=jYfAR2fk8Oo"


def teste_referencia(pasta, st):
    """Diagnóstico: baixa um vídeo de referência (baixa resolução) e mede o ritmo de edição — cortes por
    minuto, duração média das tomadas, folhas de quadros e a legenda automática (roteiro)."""
    import glob
    import shutil
    ref = os.path.join(pasta, "ref")
    os.makedirs(ref, exist_ok=True)
    rel, log = {"url": TESTE_REF}, []
    arq = None
    for cli in ("default", "tv,web_safari", "mweb", "ios"):
        cmd = ["yt-dlp", TESTE_REF, "-f", "bv*[height<=360]+ba/b[height<=360]/worst", "--merge-output-format", "mp4",
               "-o", os.path.join(ref, "v.%(ext)s"), "--write-auto-subs", "--write-subs", "--sub-langs", "pt.*,pt",
               "--sub-format", "vtt", "--no-playlist", "--quiet", "--no-warnings"]
        if cli != "default":
            cmd += ["--extractor-args", f"youtube:player_client={cli}"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        log.append(f"{cli}: rc={r.returncode} {r.stderr[-400:]}")
        achados = [f for f in glob.glob(os.path.join(ref, "v.*")) if f.endswith((".mp4", ".webm", ".mkv"))]
        if achados:
            arq = achados[0]
            break
    rel["log"] = log
    saidas = []
    if arq:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", arq],
                                   capture_output=True, text=True).stdout.strip() or 0)
        rel["duracao"] = dur
        r = subprocess.run(["ffmpeg", "-hide_banner", "-i", arq, "-vf", "select='gt(scene,0.30)',showinfo", "-an", "-f", "null", "-"],
                           capture_output=True, text=True)
        cortes = [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]
        rel["cortes"] = [round(c, 2) for c in cortes]
        if cortes:
            tomadas = [b - a for a, b in zip([0.0] + cortes, cortes + [dur])]
            rel["tomada_media"] = round(sum(tomadas) / len(tomadas), 2)
            rel["tomada_mediana"] = round(sorted(tomadas)[len(tomadas) // 2], 2)
            rel["cortes_por_minuto"] = [sum(1 for c in cortes if m * 60 <= c < (m + 1) * 60) for m in range(int(dur // 60) + 1)]
        # loudness ao longo do tempo (fala x trilha)
        r = subprocess.run(["ffmpeg", "-hide_banner", "-i", arq, "-af", "ebur128=peak=none", "-f", "null", "-"],
                           capture_output=True, text=True)
        ms = re.findall(r"t:\s*([\d.]+).*?M:\s*(-?[\d.]+)", r.stderr)
        rel["loudness_m_por_s"] = [float(m) for t, m in ms if abs(float(t) - round(float(t))) < 0.05][:2000]
        # folhas de quadros: abertura (1 q/s, 0-90 s), um item inteiro (47-114 s) e o vídeo todo (1 q/10 s)
        for nome, ini, fim, fps in (("abertura", 0, 60, 1), ("abertura2", 60, 120, 1), ("item20", 47, 114, 1),
                                    ("final", max(dur - 120, 0), dur, 1), ("geral", 0, dur, 0.1)):
            dest = os.path.join(pasta, f"ref_{nome}.jpg")
            n = int((fim - ini) * fps) + 1
            cols = 10
            rows = max(1, -(-n // cols))
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(ini), "-t", str(fim - ini), "-i", arq,
                            "-vf", f"fps={fps},scale=192:-2,drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
                                   f"text='%{{eif\\:t+{ini}\\:d}}':x=4:y=4:fontsize=16:fontcolor=yellow:box=1:boxcolor=black,"
                                   f"tile={cols}x{rows}", "-frames:v", "1", "-q:v", "4", dest], capture_output=True)
            if os.path.exists(dest):
                saidas.append(dest)
        # trecho de áudio da abertura (trilha + efeitos) e da transição entre itens
        for nome, ini, d in (("ref_audio_abertura.mp3", 0, 60), ("ref_audio_item.mp3", 100, 30)):
            dest = os.path.join(pasta, nome)
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(ini), "-t", str(d), "-i", arq,
                            "-vn", "-b:a", "96k", dest], capture_output=True)
            if os.path.exists(dest):
                saidas.append(dest)
        subs = glob.glob(os.path.join(ref, "*.vtt"))
        if subs:
            dest = os.path.join(pasta, "ref_legenda.vtt")
            shutil.copy(subs[0], dest)
            saidas.append(dest)
    destino = os.path.join(pasta, "teste_referencia.json")
    gravar(destino, rel)
    pub = publicador()
    if pub:
        pub(destino, *saidas)


def teste_corrido(pasta, st):
    """Teste da fórmula dos tops (trailer corrido) com o pedido que já está na release, SEM mexer no vídeo
    publicado: os arquivos saem com o prefixo "corrido_"."""
    global publicador
    job = ler(os.path.join(pasta, "job.json"))
    job["edicao"] = "corrido"
    job["legenda_estilo"] = "nenhuma"
    job["musica"] = False
    for c in job.get("cenas", []):  # pedido antigo sem ficha: ficha só com o nome do jogo do capítulo
        if c.get("capitulo") and not c.get("ficha") and c.get("assunto"):
            c["ficha"] = {"jogo": c["assunto"]}
    gravar(os.path.join(pasta, "job.json"), job)
    original = publicador

    def pub_teste():
        p = original()
        if not p:
            return None

        def pub(*paths):
            novos = []
            for x in paths:
                y = os.path.join(os.path.dirname(x), "corrido_" + os.path.basename(x))
                shutil.copy(x, y)
                novos.append(y)
            p(*novos)
        return pub
    publicador = pub_teste
    preparar(pasta, st)


TRECHOS_TESTE = [(315.5, 321.0), (410.5, 419.0), (420.5, 428.5)]


def teste_trecho(pasta, st):
    """Diagnóstico: transcrição detalhada (sem dicas, com probabilidade por palavra) de trechos da gravação."""
    import numpy as np
    from faster_whisper import WhisperModel
    job = ler(os.path.join(pasta, "job.json"))
    audio = fala._audio16k(os.path.join(pasta, job["voz"]["arquivo"]))
    model = WhisperModel("large-v3", device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4)
    rel = []
    for a, b in TRECHOS_TESTE:
        clip = audio[int(a * 16000):int(b * 16000)].astype(np.float32)
        for prompt in (None, "Em julho de 2022, mil novecentos"):
            segs, _ = model.transcribe(clip, language="pt", word_timestamps=True, vad_filter=False, beam_size=5,
                                       initial_prompt=prompt, condition_on_previous_text=False)
            rel.append({"trecho": [a, b], "prompt": prompt, "palavras": [
                (round(a + w.start, 2), round(a + w.end, 2), w.word, round(w.probability, 2)) for sg in segs for w in sg.words]})
    destino = os.path.join(pasta, "teste_trecho.json")
    gravar(destino, rel)
    pub = publicador()
    if pub:
        pub(destino)


QUADROS_TESTE = ["madison_t0.mp4", "madison_t1.mp4", "madison_t2.mp4"]


def teste_quadros(pasta, st):
    """Diagnóstico: folha de quadros (1 a cada 2 s, com o tempo) dos vídeos do cache, para escolher trechos."""
    saidas = []
    for nome in QUADROS_TESTE:
        src = os.path.join(RAW, nome)
        if not os.path.exists(src):
            garantir_assets(["MADiSON"], permitir_vazio=True, trailers={"MADiSON": 3})
        if not os.path.exists(src):
            continue
        dest = os.path.join(pasta, "quadros_" + nome.replace(".mp4", ".jpg"))
        ffmpeg("-i", src, "-vf", "fps=1/2,scale=240:-2,drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
               "text='%{pts\\:hms}':x=3:y=3:fontsize=14:fontcolor=yellow:box=1:boxcolor=black,tile=10x8",
               "-frames:v", 1, "-q:v", 4, dest)
        saidas.append(dest)
    pub = publicador()
    if pub and saidas:
        pub(*saidas)


def teste_links(pasta, st):
    """Diagnóstico: baixa os links fixos da biblioteca de um jogo (NARRADO_JOGO) e publica uma folha com
    quadros de cada um (teste_links.jpg) + o resumo (teste_links.json)."""
    import io
    import contextlib
    from PIL import Image
    jogo = os.environ.get("NARRADO_JOGO") or "Plants on Fire"
    itens = [x for x in (ler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "biblioteca_fixa.json")) or [])
             if x.get("jogo") == jogo and x.get("url")]
    rel, linhas = {}, []
    for i, it in enumerate(itens):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            t = assets.baixar_link_video(it["url"], "teste_links", RAW, i) or assets.baixar_videos_site(it["url"], "teste_links", RAW)
        t = (t[0] if isinstance(t, list) and t else t) or None
        rel[it["id"]] = {"ok": bool(t), "dur": int(assets.duracao(t["arquivo"])) if t else 0, "log": buf.getvalue()[-400:]}
        if t:
            quadros = []
            d = assets.duracao(t["arquivo"])
            for k in range(6):
                q = os.path.join(RAW, f"_tl_{i}_{k}.jpg")
                try:
                    assets.ffmpeg("-ss", f"{d * (k + 0.5) / 6:.2f}", "-i", t["arquivo"], "-frames:v", 1, "-vf", "scale=-2:180", q)
                    quadros.append(Image.open(q).convert("RGB"))
                except Exception:
                    pass
            if quadros:
                linha = Image.new("RGB", (sum(q.width for q in quadros), 180))
                x = 0
                for q in quadros:
                    linha.paste(q, (x, 0))
                    x += q.width
                linhas.append(linha)
    destino = os.path.join(pasta, "teste_links.json")
    gravar(destino, rel)
    pub = publicador()
    if linhas:
        folha = Image.new("RGB", (max(l.width for l in linhas), 180 * len(linhas)))
        for k, l in enumerate(linhas):
            folha.paste(l, (0, 180 * k))
        folha.save(os.path.join(pasta, "teste_links.jpg"), quality=80)
        if pub:
            pub(os.path.join(pasta, "teste_links.jpg"))
    if pub:
        pub(destino)


def teste_steam(pasta, st):
    """Diagnóstico: nomes dos vídeos da Steam do jogo e das DLCs (para casar personagem citado com vídeo dele)."""
    job = ler(os.path.join(pasta, "job.json"))
    rel = {}
    for nome in job.get("jogos") or []:
        achado = assets.achar_jogo(nome)
        if not achado:
            continue
        appid = achado[0]
        d = json.loads(assets._get(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=portuguese"))[str(appid)]["data"]
        info = {"appid": appid, "movies": [m.get("name") for m in d.get("movies", [])], "dlc": []}
        for dl in (d.get("dlc") or [])[:60]:
            try:
                x = json.loads(assets._get(f"https://store.steampowered.com/api/appdetails?appids={dl}&l=english"))[str(dl)]
                if x.get("success"):
                    xd = x["data"]
                    info["dlc"].append({"id": dl, "nome": xd.get("name"), "movies": [m.get("name") for m in xd.get("movies", [])],
                                        "screens": len(xd.get("screenshots", []))})
            except Exception as e:
                info["dlc"].append({"id": dl, "erro": str(e)[:80]})
        rel[nome] = info
    destino = os.path.join(pasta, "teste_steam.json")
    gravar(destino, rel)
    pub = publicador()
    if pub:
        pub(destino)


def teste_carros(pasta, st):
    """Diagnóstico do nicho carros: baixa material de alguns modelos, roda a análise (sem gente, sem texto) e
    publica uma folha com um quadro de cada trecho aproveitado (carros_teste.jpg) + o resumo (carros_teste.json)."""
    from PIL import Image
    definir_nicho("carros")
    modelos = ["Hyundai i30", "Jeep Compass", "Toyota Corolla Cross"]
    infos = garantir_assets(modelos, permitir_vazio=True, trailers={m: 3 for m in modelos})
    banco = assets.banco_corrido(infos, os.path.join(pasta, "thumbs"))
    resumo = {j["nome"]: {"videos": [os.path.basename(t["arquivo"]) for t in j["trailers"]], "fotos": len(j["screens"]),
                          "segundos_bons": round(assets.segundos_de_video(banco, j["chave"]), 1)} for j in infos}
    quadros = []
    for k, m in list(banco.items())[:60]:
        src = os.path.join(RAW, m["arquivo"])
        q = os.path.join(pasta, f"tc_{len(quadros):03d}.jpg")
        try:
            if m["tipo"] == "v":
                ffmpeg("-ss", f"{m['t'] + m['dur'] / 2:.2f}", "-i", src, "-frames:v", 1, "-vf", "scale=320:180", q)
            else:
                ffmpeg("-i", src, "-frames:v", 1, "-vf", "scale=320:180", q)
            quadros.append(q)
        except Exception:
            pass
    if quadros:
        cols = 6
        folha = Image.new("RGB", (cols * 320, ((len(quadros) + cols - 1) // cols) * 180))
        for i, q in enumerate(quadros):
            folha.paste(Image.open(q).convert("RGB").resize((320, 180)), ((i % cols) * 320, (i // cols) * 180))
        folha.save(os.path.join(pasta, "carros_teste.jpg"), quality=85)
    gravar(os.path.join(pasta, "carros_teste.json"), resumo)
    print(f"teste carros: {resumo}", flush=True)
    pub = publicador()
    if pub:
        pub(*[os.path.join(pasta, x) for x in ("carros_teste.jpg", "carros_teste.json") if os.path.exists(os.path.join(pasta, x))])


def teste_job(pasta, st):
    """Teste de ponta a ponta com voz de IA a partir de um job do repositório (narrado/testes/<nome>.json):
    roda numa subpasta sem publicar por cima do projeto da release e publica só os arquivos com prefixo."""
    import shutil
    nome = os.environ.get("NARRADO_TESTE") or "carros_ia"
    origem = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testes", f"{nome}.json")
    sub = os.path.join(pasta, f"teste_{nome}")
    os.makedirs(sub, exist_ok=True)
    shutil.copy(origem, os.path.join(sub, "job.json"))
    tag = os.environ.pop("NARRADO_TAG", None)  # sem publicar: final.mp4/projeto.json da release ficam intactos
    assets.DEBUG_DIR = sub  # carros: nota do CLIP de cada quadro (vistas_debug.json/.jpg) para calibrar
    try:
        preparar(sub, st)
    finally:
        if tag:
            os.environ["NARRADO_TAG"] = tag
    pub = publicador()
    if pub:
        saidas = []
        for x in ("final.mp4", "projeto.json", "thumb_1.jpg", "thumb_2.jpg", "thumb_3.jpg", "vistas_debug.json",
                  "vistas_debug.jpg"):
            p = os.path.join(sub, x)
            if os.path.exists(p):
                d = os.path.join(sub, f"{nome}_{x}")
                shutil.copy(p, d)
                saidas.append(d)
        if saidas:
            pub(*saidas)


def teste_visao(pasta, st):
    """Diagnóstico da conferência visual do modelo: roda a preparação até escolher os trechos (biblioteca +
    análise + CLIP) e publica modelo_debug.jpg/.json (cada trecho de exterior: nota do certo x errado)."""
    os.environ["NARRADO_SO_BANCO"] = "1"
    assets.DEBUG_MODELO = pasta
    banco = preparar(pasta, st) or {}
    por = {}
    for m in banco.values():
        if m.get("tipo") == "v":
            por[m["jogo"]] = por.get(m["jogo"], 0.0) + float(m.get("dur") or 0)
    print(f"segundos de vídeo por carro depois da conferência: { {k: round(v) for k, v in por.items()} }", flush=True)
    pub = publicador()
    arqs = [os.path.join(pasta, n) for n in ("modelo_debug.jpg", "modelo_debug.json") if os.path.exists(os.path.join(pasta, n))]
    if pub and arqs:
        pub(*arqs)


def main():
    fase, pasta = sys.argv[1], os.path.abspath(sys.argv[2])
    pub = publicador()
    st = Status(pasta, fase, (lambda p: pub(p)) if pub and not fase.startswith("teste") else None)
    if fase.startswith("teste_job_"):  # teste_job_<nome>: roda narrado/testes/<nome>.json
        os.environ["NARRADO_TESTE"] = fase[len("teste_job_"):]
        fase = "teste_job"
    try:
        {"preparar": preparar, "legenda": so_legenda, "teste_transcricao": teste_transcricao,
         "teste_fontes": teste_fontes, "teste_referencia": teste_referencia, "teste_corrido": teste_corrido, "teste_trecho": teste_trecho, "teste_quadros": teste_quadros, "teste_steam": teste_steam, "teste_links": teste_links, "teste_carros": teste_carros, "teste_visao": teste_visao, "teste_job": teste_job, "thumbs": so_thumbs}.get(fase, rerender)(pasta, st)
    except Exception as e:
        traceback.print_exc()
        st.erro(str(e)[:400])
        sys.exit(1)


if __name__ == "__main__":
    main()
