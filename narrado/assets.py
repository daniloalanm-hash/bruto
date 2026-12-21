"""Busca material oficial dos jogos na Steam (screenshots + trailers) e monta o banco de cenas.

Cada jogo vira um grupo de "mídias": screenshots (imagem com movimento de câmera) e trechos de
trailer já filtrados (sem logos de abertura/encerramento, sem telas escuras ou cartelas de texto).
"""
import time
import json
import os
import re
import urllib.parse
import urllib.request
from difflib import SequenceMatcher

from comum import UA, ffmpeg, duracao, norm, run, slug

MAX_TRAILERS = 3
MAX_SHOTS_POR_TRAILER = 16
MAX_SCREENSHOTS = 10
TRECHO_MAX = 150  # segundos baixados de cada trailer


def _get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
    return urllib.request.urlopen(req, timeout=timeout).read()


ROMANOS = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}
GENERICAS = {"the", "of", "and", "game", "jogo", "de", "do", "da", "edition", "remastered", "remake", "definitive"}


def _marcas(nome):
    """Números/sequência e palavras que identificam o jogo ("underground", "2")."""
    ws = re.findall(r"[a-z0-9]+", re.sub(r"[^\w\s]", " ", nome.lower()))
    nums = {ROMANOS.get(w, w) for w in ws if w.isdigit() or w in ROMANOS}
    curtas = {"of", "de", "do", "da", "a", "e", "o", "s", "to", "in", "on", "no", "na"}
    chave = {w for w in ws if not w.isdigit() and w not in ROMANOS and w not in GENERICAS and
             (len(w) >= 4 or (len(w) <= 2 and w.isalpha() and w not in curtas))}
    return nums, chave


def mesmo_jogo(pedido, achado, minimo=0.5):
    """O resultado da loja é o MESMO jogo? Parecença do nome + número da sequência igual + as palavras
    que identificam o jogo presentes ("Need for Speed Underground 2" não vira "Need for Speed No Limits")."""
    if SequenceMatcher(None, norm(pedido), norm(achado)).ratio() < minimo:
        return False
    n1, k1 = _marcas(pedido)
    n2, k2 = _marcas(achado)
    if n1 != (n2 & n1) or (n2 - n1 and n1):
        return False
    # palavra a mais ANTES do nome pedido é outro jogo ("Augment: Anthem" ≠ "Anthem"); depois costuma ser
    # subtítulo/edição ("Mass Effect Legendary Edition"). Exceção: autor na frente ("Sid Meier's Civilization")
    ws2 = re.findall(r"[a-z0-9]+", re.sub(r"[^\w\s]", " ", achado.lower()))
    primeira = next((i for i, w in enumerate(ws2) if w in k1), None)
    if primeira and "'s" not in achado.lower() and "’s" not in achado.lower():
        antes = [w for w in ws2[:primeira] if len(w) >= 3 and w not in GENERICAS and w not in k1 and not w.isdigit()]
        if antes:
            return False
    # pedido sem número e loja com número: é outro jogo ("Anthem" ≠ "ANTHEM#9", "Hades" ≠ "Hades II").
    # Ano no nome ("Cyberpunk 2077") não conta
    if not n1 and any(not (str(x).isdigit() and 1900 <= int(x) <= 2100) for x in n2):
        return False
    return len(k1 & k2) >= max(1, round(len(k1) * 0.75))


def sigla(nome):
    """"Car Parking Multiplayer 2" -> "cpm 2" (jogo que na Steam usa só a sigla: "CPM 2")."""
    ws = re.findall(r"[a-z0-9]+", str(nome).lower())
    letras = [w for w in ws if not w.isdigit() and w not in ROMANOS]
    nums = [ROMANOS.get(w, w) for w in ws if w.isdigit() or w in ROMANOS]
    if len(letras) < 2:
        return ""
    return ("".join(w[0] for w in letras) + (" " + " ".join(nums) if nums else "")).strip()


def e_sigla(pedido, achado):
    s = sigla(pedido)
    ach = "".join(ROMANOS.get(w, w) for w in re.findall(r"[a-z0-9]+", str(achado).lower()))
    return bool(s) and ach == s.replace(" ", "")


def achar_jogo(nome, dicas=()):
    """Procura o jogo na loja da Steam e devolve (appid, nome oficial) do resultado mais parecido.
    dicas: appids de links da Steam que estavam na matéria (o jogo pode ter outro nome na loja)."""
    for appid in dicas or ():
        try:
            d = json.loads(_get(f"https://store.steampowered.com/api/appdetails?appids={appid}&filters=basic"))[str(appid)]
            if d.get("success"):
                oficial = d["data"].get("name", "")
                if mesmo_jogo(nome, oficial) or e_sigla(nome, oficial) or len(dicas) == 1:
                    print(f"Steam pelo link da matéria: {nome} = {oficial} ({appid})", flush=True)
                    return int(appid), oficial
        except Exception as e:
            print(f"aviso: appid {appid} da matéria: {e}", flush=True)
    q = urllib.parse.quote(nome)
    dados = json.loads(_get(f"https://store.steampowered.com/api/storesearch/?term={q}&cc=br&l=portuguese"))
    itens = [i for i in dados.get("items", []) if i.get("type") == "app"]
    if not itens and sigla(nome):
        # nome popular x nome na loja: "Car Parking Multiplayer 2" está na Steam como "CPM 2"
        q2 = urllib.parse.quote(sigla(nome))
        d2 = json.loads(_get(f"https://store.steampowered.com/api/storesearch/?term={q2}&cc=br&l=portuguese"))
        ach = [i for i in d2.get("items", []) if i.get("type") == "app" and e_sigla(nome, i["name"])]
        if ach:
            print(f"Steam pela sigla: {nome} = {ach[0]['name']} ({ach[0]['id']})", flush=True)
            return ach[0]["id"], ach[0]["name"]
    if not itens:
        return None
    alvo = norm(nome)
    # prefere o nome mais parecido; penaliza DLCs/trilhas/edições ("soundtrack", "dlc", "pack")
    def nota(i):
        n = norm(i["name"])
        extra = 0.25 if re.search(r"soundtrack|dlc|pack|expansion|season pass|demo", i["name"], re.I) else 0
        return SequenceMatcher(None, alvo, n).ratio() - extra
    itens = [i for i in itens if mesmo_jogo(nome, i["name"])]
    if not itens:
        return None  # nada que seja este jogo na Steam (ex.: jogo de console antigo/celular): outras fontes
    melhor = max(itens, key=nota)
    if nota(melhor) < 0.5:
        return None
    return melhor["id"], melhor["name"]


def _decodifica(p):
    """O arquivo decodifica do começo ao fim sem erro? (cópia direta de stream às vezes sai corrompida:
    "Invalid NAL unit size" — aí os trechos do trailer saem vazios no render)."""
    import subprocess
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-an", "-vf", "scale=160:-2", "-f", "null", "-"],
                       capture_output=True, text=True)
    erros = [l for l in r.stderr.splitlines() if l.strip()]
    return r.returncode == 0 and len(erros) <= 2


def tem_audio(p):
    try:
        r = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", p])
        return bool(r.stdout.strip())
    except Exception:
        return False


def _baixar_trailer(src, p):
    """Baixa os primeiros TRECHO_MAX s de um trailer (cópia direta; se sair corrompida ou o contêiner não aceitar,
    reencoda). Arquivo já baixado é conferido uma vez (marca .ok ao lado)."""
    ok = p + ".ok2"  # .ok2: baixado COM o som (o YouTube longo usa o áudio do trailer); .ok antigo era sem som
    if os.path.exists(p) and os.path.exists(ok):
        return True
    if os.path.exists(p) and _decodifica(p) and tem_audio(p):
        open(ok, "w").close()
        return True
    if os.path.exists(p) and not tem_audio(p):
        os.remove(p)  # cópia antiga, sem som: baixa de novo
    if os.path.exists(p):
        print(f"aviso: {os.path.basename(p)} estava corrompido; baixando de novo reencodando", flush=True)
        os.remove(p)
        ffmpeg("-user_agent", UA, "-i", src, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:1080",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
        open(ok, "w").close()
        return os.path.exists(p)
    try:
        ffmpeg("-user_agent", UA, "-i", src, "-t", TRECHO_MAX, "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-movflags", "+faststart", p)
        if duracao(p) < 3 or not _decodifica(p):
            raise RuntimeError("curto ou corrompido")
        open(ok, "w").close()
        return True
    except Exception:
        if os.path.exists(p):
            os.remove(p)
        ffmpeg("-user_agent", UA, "-i", src, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:1080",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
        open(ok, "w").close()
    return os.path.exists(p)


def _steam(nome, pasta, max_trailers=MAX_TRAILERS, dicas=()):
    achado = achar_jogo(nome, dicas)
    if not achado:
        return None
    appid, oficial = achado
    if not mesmo_jogo(nome, oficial):
        oficial = nome  # achado pela sigla/link: segue com o nome do roteiro (é o que os tópicos usam)
    d = json.loads(_get(f"https://store.steampowered.com/api/appdetails?appids={appid}&l=portuguese"))[str(appid)]
    if not d.get("success"):
        return None
    d = d["data"]
    chave = slug(oficial)
    info = {"chave": chave, "nome": oficial, "appid": appid, "fonte": "Steam", "screens": [], "trailers": []}
    for i, s in enumerate(d.get("screenshots", [])[:MAX_SCREENSHOTS]):
        p = os.path.join(pasta, f"{chave}_s{i}.jpg")
        if not os.path.exists(p):
            with open(p, "wb") as f:
                f.write(_get(s["path_full"]))
        info["screens"].append(p)
    for i, m in enumerate(d.get("movies", [])[:max_trailers]):
        src = None
        for k in ("mp4", "webm"):
            if m.get(k):
                src = m[k].get("max") or m[k].get("480")
                break
        src = src or m.get("hls_h264") or m.get("dash_h264")
        if not src:
            continue
        p = os.path.join(pasta, f"{chave}_t{i}.mp4")
        try:
            if _baixar_trailer(src, p):
                info["trailers"].append({"arquivo": p, "nome": m.get("name", "")})
        except Exception as e:
            print(f"aviso: trailer {i} de {oficial} falhou: {e}")
    try:
        _personagens_steam(d, appid, info, pasta, oficial)
    except Exception as e:
        print(f"aviso: personagens de {oficial}: {e}", flush=True)
    return info


# ---------------------------------------------------------------- personagens (luta, heróis, DLC)

TEXTO_ROTEIRO = ""  # o pipeline põe aqui o texto do roteiro: só baixa vídeo/imagem de personagem que é citado
_FILLER = {"trailer", "traler", "en", "jp", "pt", "br", "animated", "story", "newcos", "new", "cos", "game", "official",
           "launch", "gameplay", "character", "costume", "dlc", "classic", "teaser", "reveal", "the", "pack", "edition",
           "deluxe", "bundle", "pre", "order", "bonus", "outfit", "skin", "set", "anime", "cinematic", "opening",
           "ending", "ost", "collab", "collaboration", "final", "debut", "version", "update", "intro", "battle", "mode",
           "announcement", "announce", "release", "date", "s1", "s2", "s3", "s4", "ver", "movie", "video", "pv", "cm"}


def _palavras(t):
    import unicodedata
    t = unicodedata.normalize("NFD", str(t).lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t))


def nome_de_personagem(bruto, jogo, dlc=False):
    """'BlueMary_trailer_en' -> 'Blue Mary'; 'FATAL FURY CotW - DLC Costume "Classic Mai Shiranui"' -> 'Mai Shiranui'."""
    s = str(bruto or "")
    if dlc:
        q = re.findall(r'["“”]([^"“”]+)["“”]', s)
        s = q[-1] if q else (s.split(" - ", 1)[1] if " - " in s else s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s.replace("_", " "))
    jogo_t = set(_palavras(jogo)) | {"cotw"}
    toks = [t for t in re.findall(r"[A-Za-z0-9\-\.]+", s)]
    bons = [t for t in toks if t.lower().strip(".") not in _FILLER and t.lower().strip(".") not in jogo_t]
    nome = " ".join(bons).strip(" -.")
    return nome if len(nome.replace(" ", "")) >= 2 else ""


def citado(nome, texto):
    """O personagem é citado no texto? Todas as palavras do nome (2+ letras) aparecem; "Season Pass 3" exige o número."""
    tn = " " + " ".join(_palavras(texto)) + " "
    toks = [t for t in _palavras(nome) if len(t) >= 2 or t.isdigit()]
    if not toks:
        return False
    if re.search(r"(season|pass|vol|temporada)", " ".join(toks)) and any(t.isdigit() for t in toks):
        return f" {' '.join(toks)} " in tn  # "Season Pass 3": a sequência exata (o "2" de "Switch 2" não conta)
    toks = [t for t in toks if not t.isdigit()]
    return bool(toks) and all(f" {t} " in tn for t in toks)


def _personagens_steam(d, appid, info, pasta, oficial):
    """Vídeos e imagens de personagem/DLC citados no roteiro (o vídeo do Fatal Fury mostrava outro lutador quando
    o roteiro falava da Mai Shiranui). Marca cada arquivo com o nome em info["personagens"]."""
    texto = TEXTO_ROTEIRO
    if not texto:
        return
    chave = info["chave"]
    feitos = set()
    for i, m in enumerate(d.get("movies", [])):
        nome = nome_de_personagem(m.get("name"), oficial)
        if not nome or nome in feitos or not citado(nome, texto):
            continue
        src = None
        for k in ("mp4", "webm"):
            if m.get(k):
                src = m[k].get("max") or m[k].get("480")
                break
        src = src or m.get("hls_h264") or m.get("dash_h264")
        p = os.path.join(pasta, f"{chave}_p{i}.mp4")
        try:
            if src and _baixar_trailer(src, p):
                info["trailers"].append({"arquivo": p, "nome": m.get("name", ""), "personagem": nome})
                info.setdefault("personagens", {})[os.path.basename(p)] = nome
                feitos.add(nome)
                print(f"personagem citado: {nome} (vídeo {m.get('name')})", flush=True)
        except Exception as e:
            print(f"aviso: vídeo de {nome} falhou: {e}", flush=True)
    for dl in (d.get("dlc") or [])[:45]:
        try:
            x = json.loads(_get(f"https://store.steampowered.com/api/appdetails?appids={dl}&l=english"))[str(dl)]
        except Exception:
            continue
        if not x.get("success"):
            continue
        xd = x["data"]
        nome = nome_de_personagem(xd.get("name"), oficial, dlc=True)
        if not nome or not citado(nome, texto):
            continue
        for k, sc in enumerate(xd.get("screenshots", [])[:4]):
            p = os.path.join(pasta, f"{chave}_d{dl}_{k}.jpg")
            try:
                if not os.path.exists(p):
                    with open(p, "wb") as f:
                        f.write(_get(sc["path_full"]))
                info["screens"].append(p)
                info.setdefault("personagens", {})[os.path.basename(p)] = nome
            except Exception:
                pass
        print(f"personagem citado: {nome} (DLC {xd.get('name')}: {len(xd.get('screenshots', []))} imagens)", flush=True)


def _app_store(nome, pasta):
    """Jogos de celular: screenshots da App Store (API pública do iTunes, sem chave)."""
    q = urllib.parse.quote(nome)
    dados = json.loads(_get(f"https://itunes.apple.com/search?term={q}&entity=software&country=br&limit=10"))
    itens = [r for r in dados.get("results", []) if "Games" in (r.get("genres") or []) or
             r.get("primaryGenreName") == "Games"]
    if not itens:
        return None
    alvo = norm(nome)
    melhor = max(itens, key=lambda r: SequenceMatcher(None, alvo, norm(r.get("trackName", ""))).ratio())
    if not mesmo_jogo(nome, melhor.get("trackName", ""), 0.45):
        return None
    oficial = melhor["trackName"]
    chave = slug(oficial)
    info = {"chave": chave, "nome": oficial, "appid": f"ios-{melhor.get('trackId')}", "fonte": "App Store",
            "screens": [], "trailers": []}
    urls = (melhor.get("screenshotUrls") or []) + (melhor.get("ipadScreenshotUrls") or [])
    for i, u in enumerate(urls[:MAX_SCREENSHOTS]):
        p = os.path.join(pasta, f"{chave}_a{i}.jpg")
        try:
            if not os.path.exists(p):
                with open(p, "wb") as f:
                    f.write(_get(u))
            info["screens"].append(p)
        except Exception as e:
            print(f"aviso: screenshot da App Store falhou: {e}")
    return info if info["screens"] else None


def _youtube(nome, chave, pasta, n=2):
    """Trailer oficial no YouTube (yt-dlp). Melhor esforço: o YouTube às vezes bloqueia servidores."""
    import shutil
    import subprocess
    if not shutil.which("yt-dlp"):
        return []
    saida = []
    for i in range(n):
        p = os.path.join(pasta, f"{chave}_y{i}.mp4")
        if os.path.exists(p):
            saida.append({"arquivo": p, "nome": "YouTube"})
            continue
        tmp = os.path.join(pasta, f"{chave}_y{i}.tmp")
        try:
            r = subprocess.run(
                ["yt-dlp", f"ytsearch{n}:{nome} trailer oficial", "--playlist-items", str(i + 1),
                 "--match-filter", "duration < 900", "-f", "bv*[height<=1080][ext=mp4]+ba/bv*[height<=1080]+ba/b[height<=1080]/bv*[height<=1080]",
                 "--download-sections", f"*0-{TRECHO_MAX}", "--no-playlist", "--quiet", "--no-warnings",
                 "-o", tmp + ".%(ext)s"], capture_output=True, text=True, timeout=240)
            baixado = next((os.path.join(pasta, x) for x in os.listdir(pasta) if x.startswith(os.path.basename(tmp))), None)
            if r.returncode != 0 or not baixado:
                print(f"aviso: YouTube não liberou o trailer de {nome}: {(r.stderr or '').strip()[-200:]}")
                break
            ffmpeg("-i", baixado, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:'min(1080,ih)'",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
            os.remove(baixado)
            saida.append({"arquivo": p, "nome": "YouTube"})
        except Exception as e:
            print(f"aviso: YouTube falhou para {nome}: {e}")
            break
    return saida


RUIM_DM = re.compile(r"review|an[aá]lise|reac|react|mod\b|speedrun|tutorial|dicas|tips|how to|unboxing|"
                     r"compara|vs\.?\b|parte \d|part \d|episod|live|stream|ost|soundtrack|music|"
                     r"\bfilm|movie|filme|curta|fmv", re.I)
# jogo cujo "trailer" é filme com atores (GTA 2 de 1999 era um curta live-action): busca só gameplay
TRAILER_FILME = {"grandtheftauto2", "grandtheftauto", "grandtheftautolondon1969"}
DM_BLOQUEADOS = {"x12zlxz", "x1l4p3"}  # vídeos conferidos que não mostram o jogo (live-action)
DUR_DM = {}  # id -> duração (s) vista na busca


def titulo_do_jogo(nome, titulo):
    """O vídeo é deste jogo? Todas as palavras que identificam o jogo no título e o número da sequência."""
    n1, k1 = _marcas(nome)
    n2, k2 = _marcas(titulo)
    # número de sequência que o pedido não tem ("Silent Hill 2" quando se pediu "Silent Hill f"); ano não conta
    extra = {x for x in n2 - n1 if x.isdigit() and int(x) <= 20}
    return n1 <= n2 and k1 <= k2 and not extra


DM_FMT = {}  # id -> formatos que a API do Dailymotion diz existir (diagnóstico de qualidade)
DM_ARGS = {}  # id do Dailymotion -> argumentos extras do yt-dlp que liberaram a melhor resolução


def _info_dm(vid):
    """(maior altura disponível, nome do canal) de um vídeo do Dailymotion, via yt-dlp sem baixar.
    Sem cara de navegador o Dailymotion entrega só 216–288p; se vier abaixo de 720p, tenta de novo
    se passando por Chrome e por Safari e guarda em DM_ARGS o jeito que trouxe a maior resolução."""
    import subprocess
    melhor = (0, "", [])
    for extra in ([], ["--impersonate", "chrome"], ["--impersonate", "safari"]):
        try:
            r = subprocess.run(["yt-dlp", "-J", "--no-warnings", *extra, f"https://www.dailymotion.com/video/{vid}"],
                               capture_output=True, text=True, timeout=60)
            d = json.loads(r.stdout or "{}")
            alt = max([f.get("height") or 0 for f in d.get("formats", [])] + [d.get("height") or 0])
            if alt > melhor[0]:
                melhor = (int(alt), d.get("uploader") or d.get("channel") or "", extra)
        except Exception:
            pass
        if melhor[0] >= 720:
            break
    DM_ARGS[vid] = melhor[2]
    return melhor[0], melhor[1]


TENTADOS_DM = {}  # chave do jogo -> ids do Dailymotion já baixados (a 2ª rodada pega outros)


# ---------------------------------------------------------------- nicho carros
NICHO = os.environ.get("NARRADO_NICHO", "games")  # "carros": material de montadora, sem som original, sem gente
RUIM_CARRO = re.compile(r"\b(crash|acidente|accident|batida|toys?|brinquedos?|hot ?wheels|lego|miniaturas?|miniature|kids|"
                        r"crian[cç]as?|gta|forza|gran turismo|need for speed|assetto|beamng|games?|gameplay|jogos?|mods?|"
                        r"unboxing|comparativo|comparison|vs\.?|podcast|live|reacts?|reaction|rea[cç][aã]o|parte \d|part \d|"
                        r"leil[aã]o|auction|rc|controle remoto|drift|tuning|tunado|rebaixado|som automotivo|pared[aã]o|"
                        r"movie|film|filme|short film|curta|netflix|s[eé]ries?|epis[oó]dios?|temporada|season|"
                        r"bushfire|wildfire|inc[eê]ndio|aerial footage|news|not[ií]cias?)\b", re.I)
BOM_CARRO = re.compile(r"exterior|interior|design|driving|on the road|official|oficial|footage|b-?roll|"
                       r"walkaround|reveal|world premiere|lan[cç]amento|apresenta|first look|4k|uhd", re.I)
MONTADORAS = re.compile(r"hyundai|toyota|volkswagen|\bvw\b|fiat|jeep|chevrolet|\bgm\b|ford|renault|nissan|honda|"
                        r"peugeot|citro[eë]n|byd|gwm|caoa|chery|kia|mitsubishi|bmw|mercedes|audi|volvo|porsche|"
                        r"land rover|jaguar|ram\b|stellantis|motor1|autocar|carwow|press|media|newsroom", re.I)


MARCAS_CARRO = {"volkswagen", "vw", "chevrolet", "gm", "fiat", "toyota", "hyundai", "jeep", "ford", "renault", "nissan",
                "honda", "peugeot", "citroen", "byd", "gwm", "caoa", "chery", "kia", "mitsubishi", "bmw", "mercedes",
                "benz", "audi", "volvo", "porsche", "ram", "land", "rover", "jaguar", "suzuki", "subaru", "mazda"}


def e_carro(nome):
    """O nome é de carro (começa por uma marca de carro)?"""
    import unicodedata
    t = unicodedata.normalize("NFD", str(nome).lower())
    t = re.findall(r"[a-z0-9]+", "".join(c for c in t if not unicodedata.combining(c)))
    return bool(t) and t[0] in MARCAS_CARRO


def carro_no_titulo(nome, titulo):
    """O vídeo é DESTE modelo? Todas as palavras do modelo (fora a marca) como palavra inteira no título —
    "Volkswagen Gol" não aceita Transporter/Multivan; "Corolla" sozinho não aceita "Corolla Cross"."""
    import unicodedata
    def toks(t):
        t = unicodedata.normalize("NFD", str(t).lower())
        t = "".join(c for c in t if not unicodedata.combining(c))
        return re.findall(r"[a-z0-9]+", t)
    pedido, achado = toks(nome), toks(titulo)
    modelo = [w for w in pedido if w not in MARCAS_CARRO] or pedido
    aceitas = set(pedido)
    if not all(w in achado for w in modelo):
        # mesmo carro com outro nome no título ("BMW 118i" = "BMW 1 Series 2012"; "CLA 200" = "CLA 2014")
        alts = MODELO_EQUIV.get(tuple(modelo), [])
        alt = next((a for a in alts if all(w in achado for w in a)), None)
        if not alt:
            return False
        if any(w in achado and w not in alt for w in CARROCERIA_OUTRA):
            return False  # "1 Series M Coupe", "CLA Shooting Brake": outra carroceria
        aceitas |= set(alt)
    marcas = [w for w in pedido if w in MARCAS_CARRO]
    if marcas and not any(m in achado for m in marcas + (["vw"] if "volkswagen" in marcas else [])):
        return False  # sempre exige a marca: "Territory" sozinho trouxe trailer de filme e queimada na Austrália
    # palavra a mais logo depois do modelo que muda o carro (Corolla Cross, Onix Plus? aceita; Cross não)
    if "cross" in achado and "cross" not in pedido:
        return False
    # outra carroceria ou a versão de rali/pista: "BMW 1 Series Cabrio" não é o 118i hatch, "Lancer Evolution"/WRC
    # e onboard de subida de montanha não são o Lancer GT de rua
    if any(w in achado and w not in aceitas for w in OUTRO_CARRO):
        return False
    return True


# nomes alternativos do mesmo carro nos títulos dos vídeos (modelo sem a marca -> listas de palavras aceitas)
MODELO_EQUIV = {
    ("118i",): [["1", "series"], ["serie", "1"], ["1er"], ["116i"], ["120i"], ["f20"]],
    ("cla", "200"): [["cla"]],
    ("308", "cc"): [["308", "cabriolet"], ["308", "cabrio"]],
}
OUTRO_CARRO = ("ralliart", "cabrio", "cabriolet", "convertible", "conversivel", "roadster", "coupe", "cupe", "shooting", "sportback",
               "evolution", "evo", "wrc", "rally", "rallye", "ralli", "hillclimb", "onboard", "racing", "race", "pikes",
               "trackday", "kart")
CARROCERIA_OUTRA = ("coupe", "convertible", "cabrio", "cabriolet", "shooting", "brake", "m135i", "m140i", "45", "amg")


ANOS_CARRO = {}  # modelo -> (ano mínimo, ano máximo) da geração citada no roteiro (vem da ficha do capítulo)


def anos_da_ficha(texto):
    """"2019 a 2024", "2017–2022", "2018" -> (2019, 2024). None se não houver ano."""
    anos = [int(x) for x in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", str(texto or ""))]
    return (min(anos), max(anos)) if anos else None


def geracao_ok(nome, titulo, publicado=None):
    """Vídeo da geração certa? Com a geração definida na ficha, o título PRECISA ter um ano dentro da faixa:
    título sem ano trouxe o C4 Cactus 2014 (outra carroceria) e "2023 all-new" trouxe o Territory novo.
    Lançamento de geração nova no último ano da faixa também sai."""
    faixa = ANOS_CARRO.get(nome)
    if not faixa:
        return True
    anos = [int(x) for x in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", str(titulo))]
    if not anos and publicado and faixa[0] <= publicado <= faixa[1] and \
            not re.search(r"all[- ]new|new generation|next[- ]gen|nova gera[cç][aã]o", str(titulo), re.I):
        # título sem ano ("BMW 118i Sport Line - Exterior Design", vídeo oficial de lançamento): vale o ano em
        # que o vídeo foi publicado, se for dentro da geração
        return True
    if not anos or not any(faixa[0] <= a <= faixa[1] for a in anos):
        return False
    if re.search(r"all[- ]new|new generation|next[- ]gen|nova gera[cç][aã]o|novo modelo|second generation|2nd gen",
                 str(titulo), re.I) and max(anos) >= faixa[1]:
        return False
    # salão do automóvel no último ano da faixa é a estreia da geração SEGUINTE ("Francfort 2015 : Kia Sportage")
    if max(anos) >= faixa[1] and SALAO.search(str(titulo)):
        return False
    return True


SALAO = re.compile(r"frankfurt|francfort|fran[ck]oforte|iaa\b|geneva|gen[eè]ve|genf|genebra|ginevra|paris|mondial|"
                   r"detroit|naias|los angeles|la auto|new york|chicago|tokyo|t[oó]quio|shanghai|beijing|pequim|"
                   r"auto ?show|motor ?show|sal[aã]o|salon|premi[eè]re|world premiere|reveal|debut|unveil|"
                   r"nouveau|nouvelle|neue[rn]?\b|nuevo|nueva|the new|o novo|a nova", re.I)


def _so_ano_de_virada(nome, titulo, sobre=""):
    """Foto cujo único ano é o 1º da geração: nesse ano ainda rodava a geração anterior (3008 2016 minivan).
    Passa só com sinal da geração nova: código de chassi "(P84E)", "II"/"Mk2", "second generation"."""
    faixa = ANOS_CARRO.get(nome)
    anos = {int(x) for x in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", str(titulo))}
    if not faixa or anos != {faixa[0]}:
        return False
    texto = re.sub(r"<[^>]+>", " ", f"{titulo} {sobre}")
    return not re.search(r"all[- ]new|new generation|second generation|third generation|2nd gen|3rd gen|"
                         r"nova gera|\b(II|III|IV)\b|\bMk ?[2-9]\b|\([A-Z]{1,2}\d{2}[A-Z]?\)", texto)


def _dailymotion_carro(nome, chave, pasta, n=3, extra=False):
    """Vídeos de um modelo de carro no Dailymotion: design exterior/interior, rodando, lançamento oficial.
    Fora: crash test, brinquedo, jogo de corrida, comparativo. Apresentador na câmera sai depois, na análise."""
    import subprocess
    import shutil
    if not shutil.which("yt-dlp"):
        return []
    tentados = TENTADOS_DM.setdefault(chave, set())
    vistos, cands = set(tentados), []
    termos = ((f"{nome} exterior design", 3), (f"{nome} interior design", 3), (f"{nome} driving", 2),
              (f"{nome} official", 2), (nome, 1))
    faixa = ANOS_CARRO.get(nome)
    if faixa:  # busca também pelos anos da geração (a busca só pelo nome traz o modelo atual)
        meio = (faixa[0] + faixa[1]) // 2
        termos = tuple((f"{t} {meio}" if i < 3 else t, p + (1 if i < 3 else 0)) for i, (t, p) in enumerate(termos)) + \
            ((f"{nome} {faixa[0]}", 3), (f"{nome} {faixa[1]}", 2))
    if extra:
        termos = ((f"{nome} footage", 3), (f"{nome} on the road", 2), (f"{nome} review", 1), (f"{nome} test drive", 1))
        if faixa:  # a 2ª rodada também precisa trazer a geração certa (título sem ano não passa)
            termos = tuple((f"{nome} {a}", 3) for a in range(faixa[0], faixa[1] + 1)) + \
                tuple((f"{t} {(faixa[0] + faixa[1]) // 2}", p) for t, p in termos)
    for termo, peso in termos:
        try:
            d = json.loads(_get("https://api.dailymotion.com/videos?" + urllib.parse.urlencode(
                {"search": termo, "fields": "id,title,duration,available_formats,created_time", "limit": 15, "sort": "relevance"})))
        except Exception as e:
            print(f"aviso: busca no Dailymotion falhou ({termo}): {e}")
            continue
        for k, v in enumerate(d.get("list", [])):
            t, dur = v.get("title", ""), v.get("duration") or 0
            if v["id"] in vistos or not carro_no_titulo(nome, t) or RUIM_CARRO.search(t) or not 20 <= dur <= 900:
                continue
            pub = time.gmtime(v["created_time"]).tm_year if v.get("created_time") else None
            if not geracao_ok(nome, t, pub):
                print(f"descartado (outra geração): {t[:70]}" + (f" (publicado {pub})" if pub else ""), flush=True)
                continue
            vistos.add(v["id"])
            DM_FMT[v["id"]] = ",".join(v.get("available_formats") or [])[-30:]
            bonus = 2 if BOM_CARRO.search(t) else 0
            if faixa and re.search(r"\b(19[5-9]\d|20[0-4]\d)\b", t):
                bonus += 1.5  # ano da geração no título: certeza maior de que é o carro certo
            cands.append((-(peso + bonus) + k * 0.1, v["id"], t))
    cands.sort()
    avaliados = []
    for ordem, vid, titulo in cands[:12 if extra else 10]:
        alt, canal = _info_dm(vid)
        oficial = bool(MONTADORAS.search(f"{canal}"))
        nota = (2 if alt >= 1080 else 1.5 if alt >= 720 else 0.3 if alt >= 480 else -1) + (1.5 if oficial else 0) - ordem * 0.2
        avaliados.append((-nota, alt, vid, titulo))
        print(f"Dailymotion candidato: {titulo[:60]} | {alt}p {' '.join(DM_ARGS.get(vid, []))} | {canal} | site: {DM_FMT.get(vid, '?')}", flush=True)
    avaliados.sort()
    if any(a >= 720 for _, a, _, _ in avaliados):
        avaliados = [x for x in avaliados if x[1] >= 720]
    saida = []
    for _, _alt, vid, titulo in avaliados[: n + 3]:
        if len(saida) >= n:
            break
        tentados.add(vid)
        i = len(saida) + (10 if extra else 0)
        p = os.path.join(pasta, f"{chave}_c{i}_{vid}.mp4")
        if os.path.exists(p):
            saida.append({"arquivo": p, "nome": titulo})
            continue
        tmp = os.path.join(pasta, f"{chave}_c{i}_{vid}.tmp")
        try:
            r = subprocess.run(["yt-dlp", *DM_ARGS.get(vid, []), f"https://www.dailymotion.com/video/{vid}", "--no-playlist", "--quiet",
                                "--no-warnings", "-f", "bv*[height<=1080]/b[height<=1080]",
                                "--download-sections", f"*0-{TRECHO_MAX}", "-o", tmp + ".%(ext)s"],
                               capture_output=True, text=True, timeout=240)
            baixado = next((os.path.join(pasta, x) for x in os.listdir(pasta) if x.startswith(os.path.basename(tmp))),
                           None)
            if r.returncode != 0 or not baixado:
                print(f"aviso: Dailymotion não baixou {titulo}: {(r.stderr or '').strip()[-160:]}")
                continue
            # carro: o som original nunca vai ao ar (música de comercial dá reivindicação no YouTube)
            ffmpeg("-i", baixado, "-t", TRECHO_MAX, "-an", "-vf", "scale=-2:'min(1080,ih)'",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
            os.remove(baixado)
            print(f"Dailymotion (carro): {titulo} ({int(duracao(p))}s baixados)", flush=True)
            saida.append({"arquivo": p, "nome": titulo})
        except Exception as e:
            print(f"aviso: Dailymotion falhou para {titulo}: {e}")
    return saida


def baixar_carro(nome, pasta, max_videos=3):
    """Material de um modelo de carro: vídeos (Dailymotion) + fotos de licença livre (Wikimedia Commons)."""
    os.makedirs(pasta, exist_ok=True)
    chave = slug(nome)
    info = {"chave": chave, "nome": nome, "appid": None, "fonte": "Dailymotion", "screens": [], "trailers": []}
    info["trailers"] = _dailymotion_carro(nome, chave, pasta, n=max(2, min(4, max_videos)))
    faixa = ANOS_CARRO.get(nome)
    # geração definida: busca pelos anos dela e só aceita foto com o ano do modelo no nome/categorias
    termos = [f"{nome} {a}" for a in range(faixa[0], faixa[1] + 1)] + [nome] if faixa else [nome]
    # pouco vídeo (Territory: 1 vídeo, 19 s aproveitáveis) -> mais fotos, senão o capítulo vira o mesmo
    # trecho em loop (cada foto só entra 2 vezes)
    alvo = 4 if len(info["trailers"]) >= 2 else 10
    for termo in termos:
        if len(info["screens"]) >= alvo:
            break
        try:
            for f in imagens_commons(termo, pasta, n=alvo - len(info["screens"]), geracao=nome if faixa else None):
                arq = os.path.join(pasta, f["arquivo"])
                if arq not in info["screens"]:
                    info["screens"].append(arq)
        except Exception as e:
            print(f"aviso: fotos do Commons de '{termo}': {e}", flush=True)
    if not info["screens"] and not info["trailers"]:
        print(f"aviso: nenhum material encontrado para '{nome}'")
        return None
    print(f"{nome} (carro): {len(info['screens'])} fotos, {len(info['trailers'])} vídeos", flush=True)
    return info


def _dailymotion(nome, chave, pasta, n=2, extra=False):
    """Trailer/gameplay no Dailymotion (busca pública + yt-dlp): funciona no servidor de render, onde o YouTube
    bloqueia. Bom para jogo de console e jogo antigo que não estão na Steam."""
    import shutil
    import subprocess
    if not shutil.which("yt-dlp"):
        return []
    tentados = TENTADOS_DM.setdefault(chave, set())
    vistos, cands = set(tentados), []
    termos = ((f"{nome} trailer", 2), (f"{nome} gameplay", 1))
    if extra:
        termos = ((f"{nome} official trailer", 3), (f"{nome} trailer 4K", 2), (f"{nome} trailer oficial", 2))
    filme = chave in TRAILER_FILME
    if filme:
        termos = ((f"{nome} gameplay", 3), (f"{nome} pc gameplay", 2), (f"{nome} walkthrough", 1))
    for termo, peso in termos:
        try:
            d = json.loads(_get("https://api.dailymotion.com/videos?" + urllib.parse.urlencode(
                {"search": termo, "fields": "id,title,duration", "limit": 15, "sort": "relevance"})))
        except Exception as e:
            print(f"aviso: busca no Dailymotion falhou ({termo}): {e}")
            continue
        for k, v in enumerate(d.get("list", [])):
            t, dur = v.get("title", ""), v.get("duration") or 0
            if v["id"] in vistos or v["id"] in DM_BLOQUEADOS or not titulo_do_jogo(nome, t) or RUIM_DM.search(t) \
                    or not 25 <= dur <= (7200 if filme else 900) or (filme and (dur < 360 or re.search(r"trailer|teaser", t, re.I))):
                continue
            vistos.add(v["id"])
            DUR_DM[v["id"]] = dur
            bonus = 2 if re.search(r"trailer", t, re.I) else (1 if re.search(r"gameplay", t, re.I) else 0)
            cands.append((-(peso + bonus) + k * 0.1, v["id"], t))
    cands.sort()
    # qualidade: consulta a resolução e o canal dos melhores candidatos; vídeo de reupload borrado (360p de
    # canal qualquer) só entra se não houver nada melhor
    avaliados = []
    for ordem, vid, titulo in cands[:10 if extra else 8]:
        alt, canal = _info_dm(vid)
        oficial = bool(re.search(r"official|oficial|rockstar|playstation|xbox|nintendo|ign|gamespot|ubisoft|"
                                 r"bandai|capcom|konami|sega|square enix|ea\b|bethesda|2k|warner", f"{canal} {titulo}", re.I))
        nota = (2 if alt >= 1080 else 1.5 if alt >= 720 else 0.5 if alt >= 480 else 0) + (1.5 if oficial else 0) - ordem * 0.2
        avaliados.append((-nota, alt, vid, titulo))
        print(f"Dailymotion candidato: {titulo[:60]} | {alt}p {' '.join(DM_ARGS.get(vid, []))} | {canal}", flush=True)
    avaliados.sort()
    if any(a >= 720 for _, a, _, _ in avaliados):
        avaliados = [x for x in avaliados if x[1] >= 720]
    saida = []
    for _, _alt, vid, titulo in avaliados[: n + 2]:
        if len(saida) >= n:
            break
        tentados.add(vid)
        i = len(saida)
        p = os.path.join(pasta, f"{chave}_d{i}_{vid}.mp4")  # o id no nome: cache não troca um vídeo por outro
        if os.path.exists(p):
            saida.append({"arquivo": p, "nome": titulo})
            continue
        tmp = os.path.join(pasta, f"{chave}_d{i}_{vid}.tmp")
        # jogo antigo com abertura em filme (atores): gravação de gameplay começa pela abertura; pega do meio
        ini_dl = int(max(240, DUR_DM.get(vid, 0) * 0.35)) if filme else 0
        try:
            r = subprocess.run(["yt-dlp", *DM_ARGS.get(vid, []), f"https://www.dailymotion.com/video/{vid}", "--no-playlist", "--quiet",
                                "--no-warnings", "-f", "bv*[height<=1080]+ba/b[height<=1080]/bv*[height<=1080]/b",
                                "--download-sections", f"*{ini_dl}-{ini_dl + TRECHO_MAX}", "-o", tmp + ".%(ext)s"],
                               capture_output=True, text=True, timeout=240)
            baixado = next((os.path.join(pasta, x) for x in os.listdir(pasta) if x.startswith(os.path.basename(tmp))),
                           None)
            if r.returncode != 0 or not baixado:
                print(f"aviso: Dailymotion não baixou {titulo}: {(r.stderr or '').strip()[-160:]}")
                continue
            ffmpeg("-i", baixado, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:'min(1080,ih)'",
                   "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
            os.remove(baixado)
            print(f"Dailymotion: {titulo} ({int(duracao(p))}s baixados)", flush=True)
            saida.append({"arquivo": p, "nome": titulo})
        except Exception as e:
            print(f"aviso: Dailymotion falhou para {titulo}: {e}")
    return saida


def baixar_link_video(url, chave, pasta, i):
    """Vídeo de um link colado na tela (X/Twitter, Dailymotion, Vimeo, Reddit… tudo que o yt-dlp abre).
    Baixa os primeiros TRECHO_MAX s em até 1080p, sem áudio. Devolve o trailer ou None."""
    import hashlib
    import shutil
    import subprocess
    if not shutil.which("yt-dlp"):
        return None
    p = os.path.join(pasta, f"{chave}_l{hashlib.md5(url.encode()).hexdigest()[:8]}.mp4")
    if os.path.exists(p) and duracao(p) > 2:
        return {"arquivo": p, "nome": url}
    tmp = p[:-4] + ".tmp"
    try:
        r = subprocess.run(["yt-dlp", url, "--no-playlist", "--quiet", "--no-warnings",
                            "-f", "bv*[height<=1080]+ba/b[height<=1080]/bv*[height<=1080]/b", "--download-sections", f"*0-{TRECHO_MAX}",
                            "-o", tmp + ".%(ext)s", "--print", "after_move:%(title)s"],
                           capture_output=True, text=True, timeout=300)
        baixado = next((os.path.join(pasta, x) for x in os.listdir(pasta) if x.startswith(os.path.basename(tmp))), None)
        if r.returncode != 0 or not baixado:
            print(f"aviso: não consegui baixar o link {url}: {(r.stderr or '').strip()[-200:]}", flush=True)
            return None
        ffmpeg("-i", baixado, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:'min(1080,ih)'",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
        os.remove(baixado)
        print(f"link: {r.stdout.strip()[:80]} ({int(duracao(p))}s)", flush=True)
        return {"arquivo": p, "nome": r.stdout.strip()[:120] or url}
    except Exception as e:
        print(f"aviso: link {url} falhou: {e}", flush=True)
        return None


def ids_rockstar(url):
    """Ids dos vídeos do player da Rockstar citados numa página do site (trailers do GTA VI etc.).
    A página do trailer pedido vem primeiro."""
    try:
        html = _get(url).decode("utf-8", "replace").replace('\\"', '"')
    except Exception as e:
        print(f"aviso: não abri {url}: {e}", flush=True)
        return []
    vids = re.findall(r'\{"key":"([\w-]+)","id":\{[^}]*"all":"(\w+)"\},"player":"rockstar"', html)
    vids += [("", v) for v in re.findall(r'videoplayer\?id=(\w+)', html)]
    pedido = url.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1]
    vids.sort(key=lambda kv: kv[0] != pedido)
    # link direto de um vídeo (rockstargames.com/br/videos/rk721912?resolution=2160p&embed): o id está no caminho
    m = re.search(r"/videos/(?:video/)?([A-Za-z0-9]+)(?:[/?#]|$)", url)
    if m:
        vids.insert(0, ("", m.group(1)))
    return list(dict.fromkeys(v for _, v in vids))


def arquivo_rockstar(vid):
    """URL do maior arquivo (até 1080p) de um vídeo do player da Rockstar (JSON público do videos.rockstargames.com)."""
    for ctx in ("-context-site", "", "-context-embed"):
        try:
            d = json.loads(_get(f"https://videos.rockstargames.com/v4/{vid}/data/en_us{ctx}.json")).get("data") or {}
        except Exception:
            continue
        files = ((d.get("video") or {}).get("files")) or []
        def alt(f):
            m = re.search(r"(\d{3,4})", str(f.get("resolution") or ""))
            return int(m.group(1)) if m else 0
        bons = sorted((f for f in files if f.get("src")), key=lambda f: (alt(f) <= 1080, alt(f)), reverse=True)
        if bons:
            src = bons[0]["src"]
            return src if src.startswith("http") else "https://videos.rockstargames.com" + ("" if src.startswith("/") else "/") + src
    return None


def baixar_espalhado(src, p, janelas=None, cada=12.0):
    """Baixa um vídeo para virar banco de trechos. Vídeo curto: os primeiros TRECHO_MAX s. Vídeo longo (gameplay
    de 20+ min): janelas espalhadas pelo vídeo todo, juntas num arquivo — senão só sobra o comecinho."""
    total = 0.0
    try:
        r = run(["ffprobe", "-v", "error", "-user_agent", UA, "-show_entries", "format=duration", "-of", "csv=p=0", src])
        total = float(r.stdout.strip() or 0)
    except Exception:
        total = 0.0
    if total < TRECHO_MAX * 2:
        ffmpeg("-user_agent", UA, "-i", src, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:'min(1080,ih)'",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
        return
    if janelas is None:
        # quanto mais longo o vídeo, mais janelas: um vídeo oficial de 30 min rende ~12 min de material variado
        janelas = int(min(64, max(18, total / 28)))
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        partes = []
        ini, fim = total * 0.04, total * 0.96 - cada
        for k in range(janelas):
            t0 = ini + (fim - ini) * k / max(janelas - 1, 1)
            q = os.path.join(tmp, f"j{k:02d}.mp4")
            try:
                ffmpeg("-user_agent", UA, "-ss", f"{t0:.1f}", "-i", src, "-t", f"{cada:.1f}", "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-af", "apad", "-shortest",
                       "-vf", "scale=-2:'min(1080,ih)',fps=30", "-c:v", "libx264", "-preset", "veryfast", "-crf", 20,
                       "-video_track_timescale", "15360", q)
                if duracao(q) > 2:
                    partes.append(q)
            except Exception as e:
                print(f"aviso: janela {k} não baixou: {e}", flush=True)
        lista = os.path.join(tmp, "lista.txt")
        with open(lista, "w") as f:
            f.writelines(f"file '{x}'\n" for x in partes)
        ffmpeg("-f", "concat", "-safe", 0, "-i", lista, "-c", "copy", p)
    print(f"vídeo longo ({total / 60:.0f} min): {len(partes)} janelas de {cada:.0f}s espalhadas", flush=True)


def gameplay_longo(nome, chave, pasta, janelas=24, cada=10.0):
    """Vídeo longo (YouTube): uma gameplay comprida do Dailymotion (de preferência sem comentário), da qual saem
    janelas espalhadas — variedade de cenas que trailer nenhum dá para 5-10 min de vídeo."""
    import shutil
    import subprocess
    if not shutil.which("yt-dlp"):
        return None
    cands = []
    for termo in (f"{nome} gameplay no commentary", f"{nome} gameplay walkthrough", f"{nome} gameplay"):
        try:
            d = json.loads(_get("https://api.dailymotion.com/videos?" + urllib.parse.urlencode(
                {"search": termo, "fields": "id,title,duration", "limit": 15, "sort": "relevance"})))
        except Exception as e:
            print(f"aviso: busca de gameplay falhou ({termo}): {e}", flush=True)
            continue
        for k, v in enumerate(d.get("list", [])):
            t, dur = v.get("title", ""), v.get("duration") or 0
            if not titulo_do_jogo(nome, t) or RUIM_DM.search(t) or not 600 <= dur <= 4 * 3600:
                continue
            # só vídeo que É gameplay: review/opinião/podcast tem gente falando na câmera ("Baldur's Gate 3 avis")
            if not re.search(r"gameplay|walkthrough|playthrough|longplay|no commentary|sem coment|partie|let'?s play|"
                             r"part \d|parte \d|episode|cap[ií]tulo", t, re.I) or \
                    re.search(r"\b(avis|review|an[áa]lise|critique|cr[íi]tica|podcast|rea[çc][ãa]o|reaction|react|"
                              r"opini|debate|discuss|news|not[íi]cia|tier ?list|impress|first look|unboxing|"
                              r"facecam|live|stream|vlog)\b", t, re.I):
                continue
            if any(c[1] == v["id"] for c in cands):
                continue
            bonus = (2 if re.search(r"no commentary|sem coment|nocommentary", t, re.I) else 0) + \
                (1 if re.search(r"4k|1080|pc|max settings|ultra", t, re.I) else 0) - \
                (2 if re.search(r"live|stream|react|facecam|let'?s play", t, re.I) else 0)
            cands.append((-bonus + k * 0.1, v["id"], t, dur))
    cands.sort()
    # 1ª volta: 720p+; jogo antigo (2004) quase só tem gameplay em 480p — 2ª volta aceita 480p
    for minimo in (720, 480):
        achado = _gameplay_dm(cands, chave, pasta, janelas, cada, minimo)
        if achado:
            return achado
    return gameplay_archive(nome, chave, pasta, janelas, cada)


def _gameplay_dm(cands, chave, pasta, janelas, cada, minimo):
    import subprocess
    for _, vid, titulo, dur in cands[:5]:
        p = os.path.join(pasta, f"{chave}_g_{vid}.mp4")
        if os.path.exists(p):
            return {"arquivo": p, "nome": titulo}
        alt, _canal = _info_dm(vid)
        if alt and alt < minimo:
            continue
        try:
            r = subprocess.run(["yt-dlp", "-g", "--no-warnings", "-f", "bv*[height<=1080]+ba/b[height<=1080]/bv*[height<=1080]/b",
                                f"https://www.dailymotion.com/video/{vid}"], capture_output=True, text=True, timeout=90)
            url = (r.stdout or "").strip().splitlines()[0] if r.returncode == 0 and r.stdout.strip() else ""
            if not url:
                continue
            baixar_espalhado(url, p, janelas=janelas, cada=cada)
            if os.path.exists(p) and duracao(p) > 60:
                print(f"gameplay longa: {titulo} ({dur // 60} min) → {int(duracao(p))}s em janelas", flush=True)
                return {"arquivo": p, "nome": titulo}
        except Exception as e:
            print(f"aviso: gameplay {titulo}: {e}", flush=True)
    return None


def gameplay_archive(nome, chave, pasta, janelas=24, cada=10.0):
    """Internet Archive (archive.org): acervo de vídeos de jogos antigos (trailers da época, gameplays gravadas,
    longplays). Fonte extra quando o Dailymotion só tem reupload borrado. Pega o .mp4 do item e baixa janelas."""
    try:
        q = f'title:("{nome}") AND mediatype:(movies)'
        d = json.loads(_get("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(
            {"q": q, "fl[]": ["identifier", "title"], "rows": 25, "output": "json", "sort[]": "downloads desc"}, doseq=True),
            timeout=40))
    except Exception as e:
        print(f"aviso: busca no Internet Archive falhou: {e}", flush=True)
        return None
    docs = d.get("response", {}).get("docs", [])
    bons = []
    for k, doc in enumerate(docs):
        t = str(doc.get("title") or "")
        if not titulo_do_jogo(nome, t) or re.search(r"\b(review|podcast|soundtrack|ost|music|reaction|news|live)\b", t, re.I):
            continue
        bonus = 2 if re.search(r"gameplay|longplay|walkthrough|playthrough|trailer|no commentary", t, re.I) else 0
        bons.append((-bonus + k * 0.05, doc["identifier"], t))
    for _, ident, titulo in sorted(bons)[:4]:
        p = os.path.join(pasta, f"{chave}_g_ia{re.sub(r'[^a-z0-9]', '', ident.lower())[:20]}.mp4")
        if os.path.exists(p) and duracao(p) > 30:
            return {"arquivo": p, "nome": titulo}
        try:
            meta = json.loads(_get(f"https://archive.org/metadata/{urllib.parse.quote(ident)}", timeout=40))
            arqs = [f for f in meta.get("files", []) if str(f.get("name", "")).lower().endswith(".mp4")]
            if not arqs:
                continue
            # o maior .mp4 é o original de melhor qualidade (as derivações "512kb" são menores)
            f = max(arqs, key=lambda f: int(f.get("height") or 0) * 10**12 + int(f.get("size") or 0))
            if int(f.get("height") or 480) < 360:
                continue
            url = f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(f['name'])}"
            baixar_espalhado(url, p, janelas=janelas, cada=cada)
            if os.path.exists(p) and duracao(p) > 30:
                print(f"Internet Archive: {titulo} → {int(duracao(p))}s", flush=True)
                return {"arquivo": p, "nome": titulo}
        except Exception as e:
            print(f"aviso: Internet Archive {ident}: {e}", flush=True)
    return None


def baixar_rockstar(url, chave, pasta, limite=4):
    """Trailers oficiais do site da Rockstar (o player deles não é aceito pelo yt-dlp)."""
    saida = []
    for vid in ids_rockstar(url)[:limite]:
        p = os.path.join(pasta, f"{chave}_r{vid}_x.mp4")  # _x: janelas espalhadas, quantidade pela duração
        try:
            if not (os.path.exists(p) and duracao(p) > 2):
                src = arquivo_rockstar(vid)
                if not src:
                    print(f"aviso: vídeo {vid} da Rockstar sem arquivo público", flush=True)
                    continue
                baixar_espalhado(src, p)
            if duracao(p) > 2:
                saida.append({"arquivo": p, "nome": f"Rockstar {vid}"})
        except Exception as e:
            print(f"aviso: vídeo {vid} da Rockstar falhou: {e}", flush=True)
    print(f"Rockstar {url}: {len(saida)} trailers oficiais", flush=True)
    return saida


def videos_do_site(url, limite=14):
    """Site oficial do jogo que não é player de vídeo (ex.: rockstargames.com/VI): procura os clipes .mp4 que a
    própria página carrega (no HTML e nos scripts do mesmo site). Pega a versão até 1920 px de cada clipe."""
    from urllib.parse import urljoin, urlparse
    try:
        html = _get(url).decode("utf-8", "replace")
    except Exception as e:
        print(f"aviso: não abri {url}: {e}", flush=True)
        return []
    base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    textos = [html]
    for js in sorted(set(re.findall(r'(?:src|href)="([^"]+\.js)"', html)))[:80]:
        alvo = urljoin(url, js)
        if urlparse(alvo).netloc != urlparse(url).netloc:
            continue
        try:
            textos.append(_get(alvo).decode("utf-8", "replace"))
        except Exception:
            continue
    achados = []
    for t in textos:
        for m in re.findall(r'["\'(]((?:https?://[^"\'()\s]+|/[^"\'()\s]+)\.mp4)["\')]', t):
            if m not in achados:
                achados.append(m)
    def largura(u):
        n = re.match(r"(\d{3,4})", os.path.basename(u))
        return int(n.group(1)) if n else 0
    # cada clipe vem em várias larguras (450, 768, 1280, 1920, 2160…): fica a de 1920 (ou 1080/1440 no vertical);
    # AV1 fica de fora (decodificar é lento)
    bons = [u for u in achados if "_av1" not in u and largura(u) in (1920, 1080, 1440)]
    if not bons:
        bons = [u for u in achados if "_av1" not in u]
    if len(bons) > limite:  # espalha pela lista (clipes de partes diferentes do site)
        passo = len(bons) / limite
        bons = [bons[int(i * passo)] for i in range(limite)]
    return [urljoin(base, u) for u in bons]


def baixar_videos_site(url, chave, pasta, limite=14):
    """Baixa os clipes achados por videos_do_site como trailers (no máximo TRECHO_MAX s cada)."""
    import hashlib
    saida = []
    for u in videos_do_site(url, limite):
        p = os.path.join(pasta, f"{chave}_w{hashlib.md5(u.encode()).hexdigest()[:8]}.mp4")
        try:
            if not (os.path.exists(p) and duracao(p) > 1):
                ffmpeg("-user_agent", UA, "-i", u, "-t", TRECHO_MAX, "-c:a", "aac", "-b:a", "128k", "-ac", 2, "-ar", 48000, "-vf", "scale=-2:'min(1080,ih)'",
                       "-c:v", "libx264", "-preset", "veryfast", "-crf", 20, p)
            if duracao(p) > 1:
                saida.append({"arquivo": p, "nome": u.rsplit("/", 1)[-1]})
        except Exception as e:
            print(f"aviso: clipe {u} não baixou: {e}", flush=True)
    print(f"site {url}: {len(saida)} clipes oficiais", flush=True)
    return saida


def baixar_imagens_materia(urls, pasta):
    """Imagens da própria matéria (mostram a novidade de verdade). Converte tudo para JPG e descarta
    miniaturas. Devolve entradas de banco {id: {...}}."""
    import hashlib
    os.makedirs(pasta, exist_ok=True)
    banco = {}
    for u in (urls or [])[:8]:
        h = hashlib.sha1(u.encode()).hexdigest()[:10]
        destino = os.path.join(pasta, f"materia_{h}.jpg")
        try:
            if not os.path.exists(destino):
                bruto = destino + ".orig"
                with open(bruto, "wb") as f:
                    f.write(_get(u, timeout=40))
                ffmpeg("-i", bruto, "-frames:v", 1, "-q:v", 2, destino)
                os.remove(bruto)
            from PIL import Image
            with Image.open(destino) as im:
                w, hh = im.size
            if w < 480 or hh < 270:
                continue
            # com texto (arte de capa com título) ou formato estranho: mostra inteira sobre fundo desfocado
            inteira = tem_texto(destino, limite=3) or not (1.2 <= w / hh <= 2.0)
            banco[f"materia_{h}"] = {"tipo": "i", "jogo": "materia", "arquivo": os.path.basename(destino),
                                     "encaixar": bool(inteira), "url": u}
        except Exception as e:
            print(f"aviso: imagem da matéria não baixou ({u[:80]}): {e}")
    print(f"matéria: {len(banco)} imagens usáveis")
    return banco


def baixar_jogo(nome, pasta, max_trailers=MAX_TRAILERS, dicas=()):
    """Material oficial do jogo: Steam; se não tiver (ou não tiver trailer), App Store e YouTube.

    max_trailers: jogo principal leva 3; jogo citado de passagem leva menos (cada trailer custa ~1 min de análise).
    """
    os.makedirs(pasta, exist_ok=True)
    info = None
    try:
        info = _steam(nome, pasta, max_trailers, dicas)
    except Exception as e:
        print(f"aviso: Steam falhou para '{nome}': {e}")
    if not info:
        try:
            info = _app_store(nome, pasta)
        except Exception as e:
            print(f"aviso: App Store falhou para '{nome}': {e}")
    if not info:
        info = {"chave": slug(nome), "nome": nome, "appid": None, "fonte": "Dailymotion", "screens": [], "trailers": []}
    if not info["trailers"]:
        # sem trailer na Steam (console, jogo antigo, celular): Dailymotion; o YouTube costuma bloquear o servidor
        info["trailers"] = _dailymotion(nome, info["chave"], pasta, n=min(2, max_trailers))
    if not info["trailers"]:
        info["trailers"] = _youtube(info["nome"], info["chave"], pasta, n=min(2, max_trailers))
    if not info["screens"] and not info["trailers"]:
        print(f"aviso: nenhum material encontrado para '{nome}'")
        return None
    print(f"{info['nome']} ({info['fonte']}): {len(info['screens'])} imagens, {len(info['trailers'])} trailers")
    return info


class Quadros:
    """Quadros do recorte central (9:16, 720 px) a 4 por segundo, extraídos no MESMO passe da detecção de
    cortes. Evita abrir o trailer em 1080p de novo para cada checagem de texto (era o grosso do tempo)."""
    FPS = 4

    def __init__(self, video, pasta):
        import subprocess
        self.pasta = pasta
        r = subprocess.run(["ffmpeg", "-hide_banner", "-i", video, "-filter_complex",
                            "[0:v]split[a][b];[a]scale=320:-2,select='gt(scene,0.32)',showinfo,nullsink;"
                            f"[b]fps={self.FPS},crop='min(iw,ih*9/16)':ih,scale=720:-2[q]",
                            "-map", "[q]", "-q:v", "3", os.path.join(pasta, "q%05d.jpg")],
                           capture_output=True, text=True, timeout=900)
        self.cortes = [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]
        self.n = len([f for f in os.listdir(pasta) if f.startswith("q")])

    def em(self, t):
        """Caminho do quadro mais próximo de t (o quadro k cobre ~ k/FPS)."""
        if not self.n:
            return None
        k = min(self.n, max(1, int(round(t * self.FPS)) + 1))
        return os.path.join(self.pasta, f"q{k:05d}.jpg")


def cortes_de_cena(video):
    """Instantes de troca de plano no trailer (detecção barata em baixa resolução)."""
    r = run(["ffmpeg", "-hide_banner", "-i", video, "-vf", "scale=320:-2,select='gt(scene,0.32)',showinfo",
             "-an", "-f", "null", "-"])
    return [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]


def medir_quadro(video, t):
    """Brilho e saturação médios de um quadro (para descartar telas escuras e cartelas de texto)."""
    r = run(["ffmpeg", "-hide_banner", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1", "-vf",
             # mede só a faixa central: tarjas pretas de trailer cinematográfico não contam como "escuro"
             "scale=320:-2,crop=iw:ih*0.6,signalstats,metadata=print", "-f", "null", "-"])
    y = re.search(r"YAVG=([\d.]+)", r.stderr)
    s = re.search(r"SATAVG=([\d.]+)", r.stderr)
    return float(y.group(1)) if y else 0, float(s.group(1)) if s else 0


EAST_URL = "https://raw.githubusercontent.com/oyyd/frozen_east_text_detection.pb/master/frozen_east_text_detection.pb"
_east = []


def _baixar_east():
    """Baixa o modelo EAST uma vez (arquivo temporário por processo: vários processos ao mesmo tempo não
    se atropelam — foi o que deixou trailers sem o filtro de texto)."""
    caminho = os.path.expanduser("~/.cache/narrado/east.pb")
    if not os.path.exists(caminho) or os.path.getsize(caminho) < 1_000_000:
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        tmp = f"{caminho}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(_get(EAST_URL, timeout=180))
        os.replace(tmp, caminho)
    return caminho


def _rede_east():
    """Detector de texto EAST (OpenCV). Acha cartelas estilizadas que o Tesseract não consegue ler."""
    if _east:
        return _east[0]
    rede = None
    try:
        import cv2
        rede = cv2.dnn.readNet(_baixar_east())
    except Exception as e:  # sem OpenCV/modelo: fica só o Tesseract
        print(f"aviso: detector EAST indisponível ({e})")
    _east.append(rede)
    return rede


def _mapa_east(png):
    """Mapa booleano (células de 4 px na imagem reduzida) do que o EAST marcou como texto."""
    rede = _rede_east()
    if rede is None:
        return None
    import cv2
    img = cv2.imread(png)
    if img is None:
        return None
    h, w = img.shape[:2]
    nw = 384
    nh = max(32, int(round(h * nw / w / 32)) * 32)
    blob = cv2.dnn.blobFromImage(cv2.resize(img, (nw, nh)), 1.0, (nw, nh), (123.68, 116.78, 103.94), True, False)
    rede.setInput(blob)
    return rede.forward("feature_fusion/Conv_7/Sigmoid")[0, 0] >= 0.8


def _quadro_central(origem, t, destino):
    """Extrai o quadro no recorte que aparece no vídeo (centro 9:16), 720 px de largura."""
    import subprocess
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if t is not None:
        args += ["-ss", f"{t:.2f}"]
    args += ["-i", origem, "-frames:v", "1", "-vf", "crop='min(iw,ih*9/16)':ih,scale=720:-2", destino]
    return subprocess.run(args).returncode == 0 and os.path.exists(destino)


def mascara_persistente(video, ini, fim, amostras=12, quadros=None):
    """Texto que fica no MESMO lugar o trailer todo (marca d'água "Captured on PS5", classificação, HUD fixo).
    Devolve o mapa dessas células (para serem ignoradas) ou None."""
    import tempfile
    import numpy as np
    mapas = []
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(amostras):
            t = ini + (fim - ini) * (i + 0.5) / amostras
            png = quadros.em(t) if quadros else os.path.join(tmp, f"m{i}.png")
            if (png and os.path.exists(png)) if quadros else _quadro_central(video, t, png):
                m = _mapa_east(png)
                if m is not None:
                    mapas.append(m)
    if len(mapas) < 6 or len({m.shape for m in mapas}) != 1:
        return None
    freq = np.mean(mapas, axis=0)
    masc = freq >= 0.5
    if not masc.any():
        return None
    # margem de 2 células em volta (o texto treme um pouco com a compressão)
    from numpy.lib.stride_tricks import sliding_window_view
    pad = np.pad(masc, 2)
    masc = sliding_window_view(pad, (5, 5)).any(axis=(2, 3))
    return masc


def _fracao_texto_east(png):
    """Fração da imagem marcada como texto pelo EAST (0 a 1)."""
    rede = _rede_east()
    if rede is None:
        return 0.0
    import cv2
    img = cv2.imread(png)
    if img is None:
        return 0.0
    h, w = img.shape[:2]
    nw = 384
    nh = max(32, int(round(h * nw / w / 32)) * 32)
    blob = cv2.dnn.blobFromImage(cv2.resize(img, (nw, nh)), 1.0, (nw, nh), (123.68, 116.78, 103.94), True, False)
    rede.setInput(blob)
    s = rede.forward("feature_fusion/Conv_7/Sigmoid")[0, 0]
    return float((s >= 0.8).mean())


def faixa_sem_texto(png, min_altura=0.45):
    """Maior faixa vertical da imagem sem texto (EAST), em frações (y0, y1). Usada nos screenshots de loja,
    que têm chamadas de marketing em cima/embaixo. None se não sobrar faixa útil."""
    rede = _rede_east()
    if rede is None:
        return None
    import cv2
    import numpy as np
    img = cv2.imread(png)
    if img is None:
        return None
    h, w = img.shape[:2]
    nw = 384
    nh = max(32, int(round(h * nw / w / 32)) * 32)
    blob = cv2.dnn.blobFromImage(cv2.resize(img, (nw, nh)), 1.0, (nw, nh), (123.68, 116.78, 103.94), True, False)
    rede.setInput(blob)
    sc = rede.forward("feature_fusion/Conv_7/Sigmoid")[0, 0]
    linhas = (sc >= 0.8).sum(axis=1) >= 2           # linha (de 4 px) com texto
    linhas = np.convolve(linhas.astype(float), np.ones(15), mode="same") > 0  # margem (~3%) em volta do texto
    melhor, ini = (0, 0), None
    for i, t in enumerate(list(linhas) + [True]):
        if not t and ini is None:
            ini = i
        elif t and ini is not None:
            if i - ini > melhor[1] - melhor[0]:
                melhor = (ini, i)
            ini = None
    y0, y1 = melhor[0] / len(linhas), melhor[1] / len(linhas)
    return (round(y0, 3), round(y1, 3)) if y1 - y0 >= min_altura else None


def _palavras_fortes(tsv):
    """Palavras que o Tesseract leu com segurança (descarta o "ruído" de folhagem, fagulhas etc.)."""
    fortes, grandes = 0, 0
    for linha in tsv.splitlines()[1:]:
        cols = linha.split("\t")
        if len(cols) < 12 or not cols[11].strip():
            continue
        conf = float(cols[10] or -1)
        nucleo = re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", cols[11].strip())
        if len(nucleo) >= 3 and nucleo.isalpha() and conf >= 70 and (nucleo.isupper() or nucleo.istitle()):
            fortes += 1
            if len(nucleo) >= 4 and nucleo.isupper() and conf >= 88:
                grandes += 1
    return fortes, grandes


def movimento(video, t, dur=1.0):
    """Quanto a imagem muda entre quadros (média do YDIF): mede a "energia" do plano para o gancho."""
    r = run(["ffmpeg", "-hide_banner", "-ss", f"{max(t, 0):.2f}", "-i", video, "-t", f"{dur:.2f}", "-vf",
             "scale=320:-2,signalstats,metadata=print:key=lavfi.signalstats.YDIF", "-f", "null", "-"])
    v = [float(x) for x in re.findall(r"YDIF=([\d.]+)", r.stderr)]
    return round(sum(v) / len(v), 2) if v else 0.0


def tem_texto(origem, t=None, limite=2, mascara=None, ocr=True, pronto=False):
    """True se a parte que aparece no vídeo (centro 9:16) tiver texto: cartela de trailer, legenda, menu.

    Combina o detector EAST (acha a região de texto, mesmo estilizado) com uma leitura do Tesseract.
    """
    import shutil
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        cor = os.path.join(tmp, "q.png")
        if pronto:  # já é o quadro do recorte central (Quadros)
            cor = origem
        else:
            args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
            if t is not None:
                args += ["-ss", f"{t:.2f}"]
            # mesmo recorte do render: centro vertical 9:16
            args += ["-i", origem, "-frames:v", "1", "-vf", "crop='min(iw,ih*9/16)':ih,scale=720:-2", cor]
            if subprocess.run(args).returncode != 0 or not os.path.exists(cor):
                return False
        if mascara is not None:
            # trailer com marca d'água fixa: só conta texto FORA dela; o Tesseract leria a marca d'água
            m = _mapa_east(cor)
            if m is not None and m.shape == mascara.shape:
                return float((m & ~mascara).mean()) >= 0.0018 * limite / 2
        if _fracao_texto_east(cor) >= 0.0018 * limite / 2:
            return True
        if not ocr or not shutil.which("tesseract"):
            return False
        # legenda/letreiro comum: uma leitura do Tesseract, contando só palavras lidas com segurança
        cinza = os.path.join(tmp, "g.png")
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", cor, "-vf", "format=gray", cinza])
        r = subprocess.run(["tesseract", cinza, "-", "--psm", "11", "-l", "eng", "tsv"], capture_output=True, text=True,
                           env={**os.environ, "OMP_THREAD_LIMIT": "1"})
        fortes, grandes = _palavras_fortes(r.stdout)
        if fortes >= limite or grandes >= 1:
            return True
    return False


NITIDEZ_MIN = 18  # variância do Laplaciano no quadro de 720 px: reupload borrado fica em 2-6; trailer oficial >100


def nitidez(png):
    """Quão nítido é o quadro (variância do Laplaciano). Baixa = borrado/esticado de baixa resolução."""
    try:
        import cv2
        im = cv2.imread(png, 0)
        if im is None:
            return None
        h = im.shape[0]
        im = im[int(h * 0.05):int(h * 0.75)]  # sem as bordas (tarjas, marca d'água no rodapé)
        return float(cv2.Laplacian(im, cv2.CV_64F).var())
    except Exception:
        return None


def _avaliar(video, a2, b2, conta, checar_pontas=True, mascara=None, quadros=None, nit_min=NITIDEZ_MIN, y_min=38):
    """Trecho [a2, b2] serve como cena? Devolve o candidato ou None (e conta o motivo)."""
    meio = (a2 + b2) / 2
    y, s = medir_quadro(video, meio)
    if y < y_min:         # escuro demais para celular
        conta["escuro"] += 1
        return None
    if s < 10 and y < 50:  # cartela de texto (fundo escuro sem cor); cena noturna dessaturada passa
        conta["cartela"] += 1
        return None
    # EAST (rápido) no meio e nas pontas; a leitura do Tesseract (lenta) só no meio, por último
    if quadros is not None:
        q = quadros.em(meio)
        nit = nitidez(q) if q and os.path.exists(q) else None
        if nit is not None and nit < nit_min:
            conta["borrado"] = conta.get("borrado", 0) + 1
            return None
    pontos = (meio, a2 + 0.3, b2 - 0.3) if checar_pontas else (meio,)

    def texto(x, ocr):
        q = quadros.em(x) if quadros else None
        if q and os.path.exists(q):
            return tem_texto(q, mascara=mascara, ocr=ocr, pronto=True)
        return tem_texto(video, x, mascara=mascara, ocr=ocr)
    if any(texto(x, False) for x in pontos) or (mascara is None and texto(meio, True)):
        conta["texto"] += 1
        return None
    return {"t": round(a2, 2), "dur": round(b2 - a2, 2), "y": y, "s": s, "mov": movimento(video, meio - 0.5)}


def trechos_bons(video):
    """Escolhe trechos de trailer que funcionam como cena, fora de abertura/encerramento.

    1º: planos inteiros (entre cortes) com 1,2 s ou mais. Trailer de edição muito rápida (corrida, ação)
    quase não tem plano tão longo: aí completa com janelas de 1,8 s ao longo do trailer — cortes rápidos
    dentro de um trecho ficam naturais no vídeo.
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        return _trechos_bons(video, Quadros(video, tmp))


def _trechos_bons(video, quadros):
    dur = duracao(video)
    marcas = [0.0] + quadros.cortes + [dur]
    # abertura (classificação etária, logos de estúdio — "20th Century Fox" leva ~8 s) e encerramento (logo/data)
    ini, fim = (dur * 0.07 if dur < 60 else max(dur * 0.07, 9.0)), dur * 0.86
    conta = {"escuro": 0, "cartela": 0, "texto": 0}
    mascara = mascara_persistente(video, ini, fim, quadros=quadros) if fim - ini > 6 else None
    candidatos = []
    planos = [(max(a, ini) + 0.1, min(b, fim) - 0.08) for a, b in zip(marcas, marcas[1:])]
    # avalia os planos mais longos primeiro e para quando já tem o bastante (a avaliação com detector de
    # texto é a parte cara; os planos longos são justamente os preferidos no fim)
    planos = sorted((p for p in planos if p[1] - p[0] >= 1.2), key=lambda p: -(p[1] - p[0]))
    for a2, b2 in planos:
        if len(candidatos) >= int(MAX_SHOTS_POR_TRAILER * 1.5):
            break
        c = _avaliar(video, a2, b2, conta, mascara=mascara, quadros=quadros)
        if c:
            candidatos.append(c)
    y_min = 38
    if len(candidatos) < 6 and conta.get("escuro", 0) + conta.get("borrado", 0) >= 12:
        y_min = 26
        # jogo de visual escuro/enevoado (Death Stranding, Alan Wake): a régua de trailer colorido joga quase tudo
        # fora; aceita cena mais escura e mais suave, ainda sem texto nem cartela
        for a2, b2 in planos:
            if len(candidatos) >= int(MAX_SHOTS_POR_TRAILER * 1.5):
                break
            if any(abs(a2 - c["t"]) < 0.5 for c in candidatos):
                continue
            c = _avaliar(video, a2, b2, conta, mascara=mascara, quadros=quadros, nit_min=10, y_min=26)
            if c:
                candidatos.append(c)
    if len(candidatos) < 4 and conta.get("borrado", 0) >= 8:
        # vídeo de jogo antigo (240p–480p de 2004): tudo é "borrado" pela régua de trailer moderno; aceita o
        # melhor dele (nitidez de reupload decente), senão o vídeo vira 2 ou 3 trechos repetidos o tempo todo
        # quase tudo "borrado" (gameplay de 1999 em 240p, câmera de cima): régua mínima, só fora o que é borrão
        nit_min = 4 if not candidatos and conta.get("borrado", 0) >= 25 else 7
        for a2, b2 in planos:
            if len(candidatos) >= int(MAX_SHOTS_POR_TRAILER * 1.5):
                break
            if any(abs(a2 - c["t"]) < 0.5 for c in candidatos):
                continue
            c = _avaliar(video, a2, b2, conta, mascara=mascara, quadros=quadros, nit_min=nit_min)
            if c:
                candidatos.append(c)
    else:
        nit_min = NITIDEZ_MIN
    n_planos = len(candidatos)
    if len(candidatos) < 6 and fim - ini > 4:
        t = ini
        while t + 1.8 <= fim and len(candidatos) < MAX_SHOTS_POR_TRAILER:
            if all(abs(t - c["t"]) > 1.8 for c in candidatos):
                c = _avaliar(video, t, t + 1.8, conta, checar_pontas=False, mascara=mascara, quadros=quadros,
                             nit_min=min(nit_min, 10) if y_min < 38 else nit_min, y_min=y_min)
                if c:
                    candidatos.append(c)
            t += 3.0
    print(f"trailer {os.path.basename(video)}: {dur:.0f}s, {len(marcas) - 1} planos, {n_planos} planos bons, "
          f"{len(candidatos) - n_planos} janelas; descartes {conta}; marca d'água fixa: {mascara is not None}",
          flush=True)
    # prioriza trechos mais longos e coloridos, mantendo a ordem do trailer
    candidatos.sort(key=lambda c: -(min(c["dur"], 4) + c["s"] / 40))
    return sorted(candidatos[:MAX_SHOTS_POR_TRAILER], key=lambda c: c["t"])


def _iniciar_processo(threads):
    try:
        import cv2
        cv2.setNumThreads(threads)
    except Exception:
        pass


def _analisar_trailer(arquivo):
    return arquivo, trechos_bons(arquivo)


def segunda_rodada(jogos_info, banco, pasta, assuntos):
    """Jogo que é assunto de algum tópico e ficou sem nenhum trecho de vídeo (os achados eram borrados):
    busca de novo no Dailymotion (outros termos, outros vídeos) e analisa só esses."""
    novos = []
    for j in jogos_info:
        if not any(norm(a) == norm(j["nome"]) or mesmo_jogo(a, j["nome"], 0.4) for a in assuntos):
            continue
        if any(m["tipo"] == "v" and m["jogo"] == j["chave"] for m in banco.values()):
            continue
        extra = _dailymotion(j["nome"], j["chave"], pasta, n=3, extra=True)
        if extra:
            print(f"{j['nome']}: sem vídeo bom; 2ª busca trouxe {len(extra)} vídeos", flush=True)
            novos.append({**j, "screens": [], "trailers": extra, "_base": len(j["trailers"])})
            j["trailers"] = j["trailers"] + extra
    if not novos:
        return banco
    for nj in novos:
        for ti, t in enumerate(nj["trailers"]):
            for c in trechos_bons(t["arquivo"]):
                mid = f"{nj['chave']}_t{nj['_base'] + ti}_{int(c['t'] * 10)}"
                banco[mid] = {"tipo": "v", "jogo": nj["chave"], "arquivo": os.path.basename(t["arquivo"]),
                              "t": c["t"], "dur": c["dur"], "mov": c.get("mov", 0), "sat": round(c["s"], 1)}
    return banco


def montar_banco(jogos_info, pasta_thumbs, progresso=None, ti0=0):
    """Gera o banco de mídias {id: {...}} e as miniaturas verticais de cada uma.

    Os trailers são analisados em paralelo (um processo por núcleo; cada um carrega a sua rede EAST).
    progresso(feitos, total) é chamado a cada trailer concluído.
    """
    from concurrent.futures import ProcessPoolExecutor, as_completed
    os.makedirs(pasta_thumbs, exist_ok=True)
    arquivos = [t["arquivo"] for j in jogos_info for t in j["trailers"]]
    analise = {}
    if arquivos:
        nucleos = os.cpu_count() or 2
        n = max(1, min(len(arquivos), nucleos))
        import multiprocessing
        from concurrent.futures import TimeoutError as Esgotou
        # "spawn": processo novo do zero. Com "fork", o filho herdava trava de thread do pai (o envio do log
        # roda em paralelo) e a 2ª rodada de análise (trailers extras) ficava parada para sempre
        ex = ProcessPoolExecutor(max_workers=n, initializer=_iniciar_processo, initargs=(max(1, nucleos // n),),
                                 mp_context=multiprocessing.get_context("spawn"))
        futuros = [ex.submit(_analisar_trailer, a) for a in arquivos]
        limite = 600 + 300 * len(arquivos) / n
        try:
            for k, f in enumerate(as_completed(futuros, timeout=limite), 1):
                try:
                    a, trechos = f.result()
                    analise[a] = trechos
                except Exception as e:
                    print(f"aviso: análise de trailer falhou: {e}", flush=True)
                if progresso:
                    progresso(k, len(arquivos))
        except Esgotou:
            print(f"aviso: análise de trailers passou de {limite:.0f}s; segue com {len(analise)} de {len(arquivos)}",
                  flush=True)
            for pr in list((getattr(ex, "_processes", None) or {}).values()):
                try:
                    pr.terminate()
                except Exception:
                    pass
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    banco = {}
    for j in jogos_info:
        antes = len(banco)
        loja = j.get("fonte") == "App Store"
        pers = j.get("personagens") or {}
        for i, p in enumerate(j["screens"]):
            if os.path.basename(p) in pers:  # arte oficial do personagem/DLC citado: entra sempre
                banco[f"{j['chave']}_s{i}"] = {"tipo": "i", "jogo": j["chave"], "arquivo": os.path.basename(p),
                                               "personagem": pers[os.path.basename(p)], "encaixar": True}
                continue
            if loja:
                # screenshot de loja: usa só a faixa sem a chamada de marketing
                faixa = faixa_sem_texto(p)
                if faixa:
                    banco[f"{j['chave']}_s{i}"] = {"tipo": "i", "jogo": j["chave"], "arquivo": os.path.basename(p),
                                                   "recorte": list(faixa)}
                continue
            if tem_texto(p, limite=4):
                continue  # screenshot de mapa/menu/legenda
            if os.environ.get("NARRADO_NICHO") == "carros":
                # foto de rua do Commons: pedestre/dono ao lado do carro não vai ao ar (GUIA_CARROS.md)
                net = _carregar_yolox()
                if net is not None and _pessoa_yolox(net, p) >= PESSOA_LIMITE:
                    print(f"foto fora (pessoa): {os.path.basename(p)}", flush=True)
                    continue
            mid = f"{j['chave']}_s{i}"
            banco[mid] = {"tipo": "i", "jogo": j["chave"], "arquivo": os.path.basename(p)}
        for ti, t in enumerate(j["trailers"]):
            for c in analise.get(t["arquivo"], []):
                mid = f"{j['chave']}_t{ti + ti0}_{int(c['t'] * 10)}"
                banco[mid] = {"tipo": "v", "jogo": j["chave"], "arquivo": os.path.basename(t["arquivo"]),
                              "t": c["t"], "dur": c["dur"], "mov": c.get("mov", 0), "sat": round(c["s"], 1),
                              **({"personagem": t["personagem"]} if t.get("personagem") else {})}
        if len(banco) == antes:  # tudo tinha texto (ex.: screenshots de loja com chamada): melhor isso que nada
            for i, p in enumerate(j["screens"][:6]):
                banco[f"{j['chave']}_s{i}"] = {"tipo": "i", "jogo": j["chave"], "arquivo": os.path.basename(p)}
    return banco


def trechos_corridos(video, extra=None):
    """Trailer para tocar CORRIDO (YouTube): todos os planos, na ordem, menos os que não podem ir ao ar —
    logos de estúdio/classificação do começo, cartelas e telas com texto (aviso de violência, menu, anúncio,
    datas), tela preta. O fim do trailer (logo do jogo) é usado à parte pelo render, no fecho do capítulo.

    Um passe só no trailer: detecção de cortes + quadros da tela inteira a 2 por segundo."""
    import shutil
    import subprocess
    import tempfile
    from PIL import Image
    dur = duracao(video)
    if dur < 6:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-i", video, "-filter_complex",
                            "[0:v]split[a][b];[a]scale=320:-2,select='gt(scene,0.30)',showinfo,nullsink;"
                            "[b]fps=2,scale=640:-2[q]", "-map", "[q]", "-q:v", "4", os.path.join(tmp, "q%05d.jpg")],
                           capture_output=True, text=True)
        cortes = [float(x) for x in re.findall(r"pts_time:([\d.]+)", r.stderr)]
        n = len([f for f in os.listdir(tmp) if f.startswith("q")])

        def quadro(t):
            k = min(max(int(t * 2) + 1, 1), max(n, 1))
            q = os.path.join(tmp, f"q{k:05d}.jpg")
            return q if os.path.exists(q) else None

        def ruim(t):
            q = quadro(t)
            if not q:
                return "sem quadro"
            im = Image.open(q).convert("L")
            h = im.height
            meio = im.crop((0, int(h * 0.15), im.width, int(h * 0.85)))
            # preto de verdade (transição, tela de carregamento): nem os pontos mais claros aparecem.
            # Jogo escuro (terror) com luz em parte da cena passa.
            hist = meio.histogram()
            tot, acum, p95 = sum(hist), 0, 0
            for v, c in enumerate(hist):
                acum += c
                if acum >= tot * 0.95:
                    p95 = v
                    break
            if p95 < 16:
                return "preto"
            if _rede_east() is None:  # sem o EAST: leitura do Tesseract (mais lenta, mas não deixa cartela passar)
                r = subprocess.run(["tesseract", q, "-", "--psm", "11", "-l", "eng", "tsv"], capture_output=True,
                                   text=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
                fortes, grandes = _palavras_fortes(r.stdout)
                return "texto" if fortes >= 2 or grandes >= 1 else None
            if _fracao_texto_east(q) >= 0.0022:
                return "texto"
            if os.environ.get("NARRADO_NICHO") == "carros" and _tem_pessoa(q):
                return "pessoa"  # apresentador/review na câmera: o canal mostra só o carro
            return None

        # logos de estúdio/distribuidora (20th Century Fox, SEGA…) costumam vir nos 10 primeiros segundos
        ini = dur * 0.06 if dur < 60 else max(dur * 0.12, 14.0)
        fim = dur * 0.92
        marcas = [0.0] + cortes + [dur]
        bons, conta, n_planos = [], {}, 0
        for a, b in zip(marcas, marcas[1:]):
            a, b = max(a, ini) + 0.05, min(b, fim) - 0.05
            if b - a < 0.6:
                continue
            n_planos += 1
            # o plano é avaliado a cada 0,5 s: só o pedaço ruim sai (cartela que aparece no meio, fade no preto)
            pts = [a + 0.25 + 0.5 * i for i in range(max(1, int((b - a) / 0.5)))]
            run_ini = None
            for t in pts + [None]:
                motivo = ruim(t) if t is not None else "fim"
                if motivo is None:
                    if run_ini is None:
                        run_ini = max(a, t - 0.25)
                    continue
                if t is not None:
                    conta[motivo] = conta.get(motivo, 0) + 1
                if run_ini is not None:
                    fim_run = min(b, (t - 0.25) if t is not None else b)
                    if fim_run - run_ini >= 1.0:
                        bons.append({"t": round(run_ini, 2), "dur": round(fim_run - run_ini, 2)})
                        if os.environ.get("NARRADO_NICHO") == "carros":
                            # um quadro por segundo do trecho: o CLIP confere cada um (gente/paisagem no meio
                            # do plano corta o trecho, não passa por ter o quadro do meio bom)
                            pasta_v = video + ".vistas"
                            os.makedirs(pasta_v, exist_ok=True)
                            dur_r = fim_run - run_ini
                            n_q = max(1, int(round(dur_r * 2)))  # 2 por segundo: vinheta curta não passa
                            qs = []
                            for iq in range(n_q):
                                tq = run_ini + dur_r * (iq + 0.5) / n_q
                                q = quadro(tq)
                                if q:
                                    destino_q = os.path.join(pasta_v, f"{int(run_ini * 10)}_{int(tq * 10)}.jpg")
                                    shutil.copyfile(q, destino_q)
                                    qs.append([round(tq, 2), destino_q])
                            if qs:
                                bons[-1]["quadros"] = qs
                                bons[-1]["quadro"] = qs[len(qs) // 2][1]
                    run_ini = None
        planos = range(n_planos)
        if extra is not None:
            try:
                extra.update(analisar_quadros(tmp))
                if extra:
                    print(f"quadros de {os.path.basename(video)}: {extra}", flush=True)
            except Exception as e:
                print(f"aviso: checagem de marca d'água falhou: {e}", flush=True)
            try:
                r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=height", "-of", "csv=p=0", video], capture_output=True, text=True)
                extra["altura"] = int(r.stdout.strip().split()[0])
            except Exception:
                pass
    print(f"trailer corrido {os.path.basename(video)}: {dur:.0f}s, {len(planos)} planos, "
          f"{sum(x['dur'] for x in bons):.0f}s aproveitáveis; descartes {conta}", flush=True)
    return bons


_yunet_assets = []


def _tem_pessoa(png):
    """Rosto de gente ocupando parte visível do quadro (YuNet). Modelo baixado antes dos processos."""
    try:
        import cv2
        if not _yunet_assets:
            caminho = os.path.expanduser("~/.cache/narrado/yunet.onnx")
            _yunet_assets.append(cv2.FaceDetectorYN.create(caminho, "", (640, 360), 0.7) if os.path.exists(caminho) else None)
        det = _yunet_assets[0]
        if det is None:
            return False
        img = cv2.imread(png)
        if img is None:
            return False
        h, w = img.shape[:2]
        det.setInputSize((w, h))
        r = det.detect(img)[1]
        return r is not None and any(f[2] * f[3] >= 0.006 * w * h for f in r)
    except Exception:
        return False


def baixar_yunet():
    caminho = os.path.expanduser("~/.cache/narrado/yunet.onnx")
    if not os.path.exists(caminho) or os.path.getsize(caminho) < 100_000:
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        tmp = f"{caminho}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(_get("https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
                         "face_detection_yunet/face_detection_yunet_2023mar.onnx", timeout=120))
        os.replace(tmp, caminho)
    return caminho


def _marca_fixa_carros(pasta_quadros, arqs, util):
    """Logo de outro canal num canto do vídeo de carro (Top Gear, Caradisiac, AutoShowTV): logo translúcida não
    some na média como a do site de jogo, mas a BORDA dela está no mesmo lugar em quase todo quadro, enquanto as
    bordas do carro e da rua mudam. Vídeo de carro não tem HUD, então não precisa do EAST confirmar."""
    import cv2
    import numpy as np
    W_, H_ = 640, 360
    passo = max(1, len(arqs) // 150)
    quadros = [cv2.imread(os.path.join(pasta_quadros, f), 0) for f in arqs[::passo]]
    quadros = [cv2.resize(q, (W_, H_)) for q in quadros if q is not None]
    if len(quadros) < 20:
        return None
    freq = np.mean([cv2.Canny(q, 60, 150) > 0 for q in quadros], axis=0)
    y0, y1, x0, x1 = int(util[0] * H_) + 4, int(util[1] * H_) - 4, int(util[2] * W_) + 4, int(util[3] * W_) - 4
    fixo = np.zeros_like(freq, dtype=bool)
    fixo[y0:y1, x0:x1] = freq[y0:y1, x0:x1] > 0.3
    # linha reta comprida (borda de tarja/janela) não é logo
    u8 = fixo.astype(np.uint8)
    hz = cv2.morphologyEx(u8, cv2.MORPH_CLOSE, np.ones((1, 11), np.uint8))
    vt = cv2.morphologyEx(u8, cv2.MORPH_CLOSE, np.ones((11, 1), np.uint8))
    linhas = cv2.morphologyEx(hz, cv2.MORPH_OPEN, np.ones((1, 81), np.uint8)) | \
        cv2.morphologyEx(vt, cv2.MORPH_OPEN, np.ones((81, 1), np.uint8))
    fixo &= ~cv2.dilate(linhas, np.ones((3, 3), np.uint8)).astype(bool)
    rw, rh = int(W_ * 0.30), int(H_ * 0.25)
    cands = []
    for cx, cy in ((x0, y0), (x1 - rw, y0), (x0, y1 - rh), (x1 - rw, y1 - rh), ((W_ - rw) // 2, y0),
                   ((W_ - rw) // 2, y1 - rh)):
        jan = fixo[cy:cy + rh, cx:cx + rw]
        if jan.sum() < 60:
            continue
        # o maior grupo de bordas juntas (a logo), não o espalhado da janela inteira
        n_c, rot, est, _ = cv2.connectedComponentsWithStats(cv2.dilate(jan.astype(np.uint8), np.ones((7, 7), np.uint8)))
        for ci in range(1, n_c):
            xa, ya, bw, bh, _ = est[ci]
            px = int((jan & (rot == ci)).sum())
            if px < 60 or bw < 10 or bh < 8 or bw * bh > W_ * H_ * 0.06 or px / (bw * bh) < 0.05:
                continue
            cands.append((px, cx + xa - 6, cy + ya - 6, bw + 12, bh + 12))
    if not cands:
        return None
    _, x, y, bw, bh = max(cands)
    # logo animada (a do 3008 pisca e as barras deslizam): só parte dela fica parada o bastante para entrar
    # na frequência de bordas — a caixa cresce em volta para cobrir a logo inteira (teste 5: sobrava o texto)
    ex, ey = min(0.5 * bw, W_ * 0.06), min(0.6 * bh, H_ * 0.06)
    x, y, bw, bh = x - ex, y - ey, bw + 2 * ex, bh + 2 * ey
    x, y = max(1.0, x), max(1.0, y)
    return [round(float(v), 4) for v in (x / W_, y / H_, min(bw, W_ - x - 1) / W_, min(bh, H_ - y - 1) / H_)]


def analisar_quadros(pasta_quadros):
    """Olha o vídeo inteiro de uma vez (os quadros a 2/s da análise) e devolve:
    - "area": a parte com imagem quando há tarja preta fixa (gameplay 4:3 dentro de 16:9) — [x, y, w, h] em fração;
    - "marca": logo/texto fixo de site num canto (jeuxvideo.com, "Alpha Gameplay", IGN) — [x, y, w, h] em fração.

    Logo sobreposta não se mexe: na MÉDIA de dezenas de quadros ela continua nítida, o jogo vira borrão. Mas HUD
    de gameplay também é fixo — por isso só conta como logo o que o EAST lê como TEXTO na imagem média."""
    import numpy as np
    from PIL import Image
    arqs = sorted(f for f in os.listdir(pasta_quadros) if f.startswith("q"))
    if len(arqs) < 30:
        return {}
    passo = max(1, len(arqs) // 80)
    pilha = np.stack([np.asarray(Image.open(os.path.join(pasta_quadros, f)).convert("L").resize((320, 180)),
                                 dtype=np.float32) for f in arqs[::passo]])
    saida = {}
    # tarja: linha/coluna acesa em menos de 15% dos quadros (um trecho em tela cheia — abertura, créditos —
    # não desfaz a tarja do resto do vídeo; ruído de compressão fica abaixo de 40)
    # (só a faixa do meio: logo de site dentro da tarja, num canto, não conta como imagem)
    acesa_col = (pilha[:, 45:126, :].max(1) > 40).mean(0)
    acesa_lin = (pilha[:, :, 80:241].max(2) > 40).mean(0)
    linhas, colunas = np.nonzero(acesa_lin > 0.15)[0], np.nonzero(acesa_col > 0.15)[0]
    if len(linhas) < 60 or len(colunas) < 100:
        return {}
    r0, r1, c0, c1 = int(linhas[0]), int(linhas[-1]) + 1, int(colunas[0]), int(colunas[-1]) + 1
    if (c1 - c0) < 312 or (r1 - r0) < 174:
        saida["area"] = [round(c0 / 320, 4), round(r0 / 180, 4), round((c1 - c0) / 320, 4), round((r1 - r0) / 180, 4)]
    if os.environ.get("NARRADO_NICHO") == "carros":
        m = _marca_fixa_carros(pasta_quadros, arqs, (r0 / 180, r1 / 180, c0 / 320, c1 / 320))
        if m:
            saida["marca"] = m
        return saida
    a0, a1, b0, b1 = r0 + 3, r1 - 3, c0 + 3, c1 - 3
    sub = pilha[:, a0:a1, b0:b1]
    media, desvio = sub.mean(0), sub.std(0)
    borda = np.maximum(np.abs(np.diff(media, axis=1, prepend=media[:, :1])),
                       np.abs(np.diff(media, axis=0, prepend=media[:1, :])))
    fixo = (borda > 18) & (desvio < 22)
    h, w = fixo.shape
    rw, rh = int(w * 0.34), int(h * 0.28)
    cands = []
    # cantos + meio do topo/rodapé (gravador de tela: "www.fraps.com", Bandicam, marca centralizada)
    for x0, y0 in ((0, 0), (w - rw, 0), (0, h - rh), (w - rw, h - rh), ((w - rw) // 2, 0), ((w - rw) // 2, h - rh)):
        ys, xs = np.nonzero(fixo[y0:y0 + rh, x0:x0 + rw])
        if len(xs) < 25:
            continue
        xa, xb = np.percentile(xs, [3, 97])
        ya, yb = np.percentile(ys, [3, 97])
        area = (xb - xa + 1) * (yb - ya + 1)
        if area < 60 or area > w * h * 0.05 or len(xs) / area < 0.10:
            continue
        cands.append((len(xs), x0 + xa - 3, y0 + ya - 3, xb - xa + 7, yb - ya + 7))
    if not cands:
        return saida
    # confirma com o EAST na imagem média em alta (média dos quadros grandes só na caixa)
    import tempfile
    for _, x, y, bw, bh in sorted(cands, reverse=True):
        X, Y = (b0 + max(0.0, x)) / 320, (a0 + max(0.0, y)) / 180
        W_, H_ = min(bw / 320, 1 - X), min(bh / 180, 1 - Y)
        try:
            grandes = [Image.open(os.path.join(pasta_quadros, f)).convert("RGB") for f in arqs[::passo][:60]]
            gw, gh = grandes[0].size
            caixa = (int(X * gw), int(Y * gh), int((X + W_) * gw), int((Y + H_) * gh))
            m = np.mean([np.asarray(g.crop(caixa), dtype=np.float32) for g in grandes], axis=0).astype("uint8")
            img = Image.fromarray(m)
            img = img.resize((max(320, img.width * 3), max(96, img.height * 3)))
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                img.save(tf.name)
                frac = _fracao_texto_east(tf.name)
            os.remove(tf.name)
        except Exception:
            frac = 0.0
        if frac >= 0.03:
            saida["marca"] = [round(float(v), 4) for v in (X, Y, W_, H_)]
            break
    return saida


def checar_marca(video):
    """Área útil + marca d'água de um vídeo já baixado (projetos antigos, sem a checagem na análise). Cacheado."""
    import json
    import subprocess
    import tempfile
    cache = video + ".quadros4.json"
    if os.path.exists(cache):
        return json.load(open(cache))
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-i", video, "-vf", "fps=0.5,scale=640:-2", "-q:v", "5",
                        os.path.join(tmp, "q%05d.jpg")], capture_output=True)
        info = analisar_quadros(tmp)
    json.dump(info, open(cache, "w"))
    if info:
        print(f"quadros de {os.path.basename(video)}: {info}", flush=True)
    return info


_VERSAO_ANALISE = None


# Versão da análise de trechos (trechos_corridos/analisar_quadros e o que eles chamam). TROQUE este valor quando
# mudar esse código: a análise guardada de outra versão não vale. (Antes era o md5 do assets.py inteiro: qualquer
# ajuste de filtro de título jogava fora ~30 min de análise.) Valor inicial = md5 da versão 73cbbb7.
ANALISE_VERSAO = "a4a6feac6c87"


def _versao_analise():
    return ANALISE_VERSAO


def _analisar_corrido(arquivo):
    """Análise dos trechos de um vídeo (a parte mais lenta da preparação). Fica guardada ao lado do vídeo, no
    material que o servidor reaproveita entre vídeos: carro que volta num vídeo novo não é analisado de novo."""
    guardada = arquivo + ".analise.json"
    try:
        tam = os.path.getsize(arquivo)
        with open(guardada, encoding="utf-8") as f:
            g = json.load(f)
        quadros_ok = all(os.path.exists(q) for t in g.get("trechos", []) for _, q in (t.get("quadros") or []))
        if g.get("versao") == _versao_analise() and g.get("tamanho") == tam and quadros_ok:
            print(f"análise reaproveitada: {os.path.basename(arquivo)}", flush=True)
            return arquivo, g["trechos"], g["extra"]
    except Exception:
        pass
    extra = {}
    trechos = trechos_corridos(arquivo, extra)
    try:
        with open(guardada + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"versao": _versao_analise(), "tamanho": os.path.getsize(arquivo), "trechos": trechos,
                       "extra": extra}, f)
        os.replace(guardada + ".tmp", guardada)
    except Exception:
        try:
            os.remove(guardada + ".tmp")
        except OSError:
            pass
    return arquivo, trechos, extra


def banco_corrido(jogos_info, pasta_thumbs, progresso=None, ti0=0):
    """Banco do vídeo longo "trailer corrido": os planos aproveitáveis de cada trailer, na ordem (o render toca
    em sequência, com o som). Screenshots passam pelo filtro de sempre."""
    from concurrent.futures import ProcessPoolExecutor, as_completed
    # a análise em processos vem ANTES de qualquer uso do OpenCV aqui no processo principal: processo filho
    # criado depois que a rede EAST já rodou no pai trava (foi o que segurou o teste por 5 h)
    arquivos = [t["arquivo"] for j in jogos_info for t in j["trailers"]]
    analise, info_arq = {}, {}
    if arquivos:
        try:
            _baixar_east()  # antes dos processos: todos usam o mesmo arquivo pronto
        except Exception as e:
            print(f"aviso: modelo EAST não baixou: {e}", flush=True)
        if os.environ.get("NARRADO_NICHO") == "carros":
            try:
                baixar_yunet()
            except Exception as e:
                print(f"aviso: detector de rosto não baixou: {e}", flush=True)
        nucleos = os.cpu_count() or 2
        import multiprocessing
        # "spawn": processo novo e limpo (fork depois do OpenCV/ONNX carregado no pai pode travar para sempre)
        with ProcessPoolExecutor(max_workers=max(1, min(len(arquivos), nucleos)), initializer=_iniciar_processo,
                                 initargs=(1,), mp_context=multiprocessing.get_context("spawn")) as ex:
            futuros = [ex.submit(_analisar_corrido, a) for a in arquivos]
            try:
                for k, f in enumerate(as_completed(futuros, timeout=240 + 90 * len(arquivos)), 1):
                    try:
                        a, trechos, extra = f.result()
                        analise[a] = trechos
                        info_arq[a] = extra
                    except Exception as e:
                        print(f"aviso: análise de trailer falhou: {e}", flush=True)
                    if progresso:
                        progresso(k, len(arquivos))
            except Exception as e:  # nunca mais segurar o servidor: segue com o que já foi analisado
                print(f"aviso: análise dos trailers passou do tempo ({e}); seguindo com {len(analise)}", flush=True)
                for f in futuros:
                    f.cancel()
                for p in list(getattr(ex, "_processes", {}).values()):
                    p.kill()
    so_telas = [dict(j, trailers=[]) for j in jogos_info]
    banco = montar_banco(so_telas, pasta_thumbs)
    for j in jogos_info:
        # vídeo de baixa resolução (gameplay antigo 360p/4:3 de site) só entra se o jogo não tiver outro
        n_bons = sum(1 for t in j["trailers"] if (info_arq.get(t["arquivo"]) or {}).get("altura", 720) >= 480)
        for ti, t in enumerate(j["trailers"]):
            ex = info_arq.get(t["arquivo"]) or {}
            if ex.get("altura", 720) < 480 and n_bons:
                print(f"descartado (baixa resolução {ex['altura']}p): {os.path.basename(t['arquivo'])}", flush=True)
                continue
            for c in analise.get(t["arquivo"], []):
                banco[f"{j['chave']}_t{ti + ti0}_{int(c['t'] * 10)}"] = {
                    "tipo": "v", "jogo": j["chave"], "arquivo": os.path.basename(t["arquivo"]),
                    "t": c["t"], "dur": c["dur"], "corrido": True,
                    **({"marca": ex["marca"]} if ex.get("marca") else {}),
                    **({"area": ex["area"]} if ex.get("area") else {}),
                    **({"quadro": c["quadro"]} if c.get("quadro") else {}),
                    **({"quadros": c["quadros"]} if c.get("quadros") else {}),
                    **({"personagem": t["personagem"]} if t.get("personagem") else {})}
    if os.environ.get("NARRADO_NICHO") == "carros":
        classificar_vistas(banco)
        try:
            conferir_modelo(banco, {j["chave"]: j["nome"] for j in jogos_info},
                            os.path.join(os.environ.get("NARRADO_RAW") or "/tmp", "_refs"), DEBUG_MODELO)
        except Exception as e:
            print(f"aviso: conferência visual do modelo falhou: {e}", flush=True)
        # foto do Commons só para carro com pouco vídeo: o nome da foto nem sempre diz a geração (o Cactus
        # 2014 entrou como "Cactus (2019)", ano da foto) e o vídeo oficial é mais confiável
        segs = {}
        for m in banco.values():
            if m.get("tipo") == "v":
                segs[m["jogo"]] = segs.get(m["jogo"], 0.0) + float(m.get("dur") or 0)
        for k_b in [k for k, m in banco.items() if m.get("tipo") == "i" and segs.get(m.get("jogo"), 0) >= FOTO_SO_ATE]:
            del banco[k_b]
        print(f"segundos de vídeo por carro: { {j: round(v) for j, v in segs.items()} } "
              f"(fotos só abaixo de {FOTO_SO_ATE:.0f} s)", flush=True)
    return banco


FOTO_SO_ATE = 90.0


# ---------------------------------------------------------------- o que cada trecho de carro mostra
# Narração fala de interior, rodas, painel… -> a tela mostra isso (render.montar_corrido). Cada trecho é
# classificado pelo quadro do meio com o CLIP (texto x imagem, sem treino), na CPU do servidor.
VISTAS = {
    "interior": ["a photo of the inside of a car with the seats", "the back seats inside a car",
                 "the leather front seats of a car interior"],
    "painel": ["a car dashboard with the steering wheel", "a close-up of the touchscreen in a car dashboard",
               "the digital instrument cluster behind a steering wheel", "a car center console with gear shifter"],
    "rodas": ["a close-up of a car alloy wheel and tire", "a close-up of a car rim"],
    "frente": ["a close-up of a car headlight", "the front grille of a car, close-up", "the front of a car"],
    "traseira": ["the rear of a car with its taillights", "a close-up of a car taillight"],
    "porta_malas": ["the open trunk of a car", "the cargo area of an SUV with the tailgate open"],
    "teto": ["a panoramic glass sunroof seen from inside a car", "a car sunroof, close-up",
             "a convertible car with its roof folding"],
    "motor": ["the engine bay of a car with the hood open", "a car engine, close-up"],
    "estrada": ["a car driving fast on a road", "a car driving on a highway", "a car driving on a curvy mountain road"],
    "exterior": ["a side view of a parked car", "a car parked in a city street", "a car photographed in a studio"],
    # o que NÃO pode ir ao ar no canal de carros (GUIA_CARROS.md): sai do banco
    "fora": ["a person", "a man talking", "a woman standing next to a car", "people in a crowd",
             "hands of a person holding a steering wheel", "a hand touching a screen", "a person driving a car",
             "a pencil sketch drawing of a car", "a designer drawing on a tablet", "a landscape with trees and no car",
             "an aerial view of a forest", "a wildfire with smoke", "a movie scene with subtitles",
             "text on a screen", "a logo on a plain background", "a black screen", "an animal"],
}
# segunda conferência, só 3 grupos (mais firme que a "fora" diluída entre 30 frases): tem gente? tem carro?
CONFERE = {
    "gente": ["a photo of a person", "a close-up of a person's face", "a man sitting in the driver's seat of a car",
              "a person's hands on a steering wheel", "a person talking to the camera",
              "people standing next to a car", "a woman sitting inside a car", "a person's arm and hand"],
    "sem_carro": ["a landscape with no car", "a building with no car in front of it", "an empty road with no car",
                  "the sky and trees", "an old church", "a city skyline", "a black screen",
                  "a blurry abstract image of lights", "a stone wall"],
    "carro": ["a photo of a car", "a car interior with nobody inside", "an empty car dashboard",
              "the empty seats of a car", "a car driving on a road", "a close-up of a car body panel",
              "the open trunk of a car", "a car wheel", "a car headlight", "a car parked in front of a building",
              "a car on a road in the countryside"],
}
CONFERE_LIMITE = 0.5   # quadro sai se gente ou sem_carro passar disso
DEBUG_DIR = None       # teste: grava vistas_debug.json/.jpg com a nota de cada quadro
_DEBUG_ACUM = []
_clip = []


def _carregar_clip():
    if _clip:
        return _clip[0]
    try:
        import open_clip  # noqa: F401
        import torch  # noqa: F401
    except ImportError:  # só o canal de carros usa: instala na hora (CPU), não pesa nos vídeos de games
        import subprocess
        import sys
        # torch e torchvision JUNTOS do índice CPU: torchvision do PyPI não casa com o torch CPU
        # ("operator torchvision::nms does not exist" e o CLIP não carrega)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "torch", "torchvision", "--index-url",
                        "https://download.pytorch.org/whl/cpu"], check=False)
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "open_clip_torch", "--extra-index-url",
                        "https://download.pytorch.org/whl/cpu"], check=False)
    try:
        import open_clip
        import torch
        torch.set_num_threads(max(1, os.cpu_count() or 1))
        modelo, _, prep = open_clip.create_model_and_transforms("ViT-B-32", pretrained="openai")
        tok = open_clip.get_tokenizer("ViT-B-32")
        nomes, frases = [], []
        for v, fs in VISTAS.items():
            for f in fs:
                nomes.append(v)
                frases.append(f)
        nomes_g, frases_g = [], []
        for g, fs in CONFERE.items():
            for f in fs:
                nomes_g.append(g)
                frases_g.append(f)
        with torch.no_grad():
            t = modelo.encode_text(tok(frases))
            t = t / t.norm(dim=-1, keepdim=True)
            tg = modelo.encode_text(tok(frases_g))
            tg = tg / tg.norm(dim=-1, keepdim=True)
        _clip.append((modelo.eval(), prep, t, nomes, torch, tg, nomes_g))
    except Exception as e:
        print(f"aviso: CLIP não carregou ({e}); trechos de carro sem classificação de vista", flush=True)
        _clip.append(None)
    return _clip[0]


PESSOA_LIMITE = 0.45  # YOLOX: confiança de "person" (ocupando 0,8%-90% do quadro) que tira o quadro
_YOLOX = []


def _carregar_yolox():
    """YOLOX-S (ONNX, release oficial no GitHub) rodando no OpenCV DNN, na CPU. None se não baixar."""
    if _YOLOX:
        return _YOLOX[0]
    net = None
    try:
        import cv2
        caminho = os.path.expanduser("~/.cache/narrado/yolox_s.onnx")
        if not os.path.exists(caminho) or os.path.getsize(caminho) < 30_000_000:
            os.makedirs(os.path.dirname(caminho), exist_ok=True)
            tmp = f"{caminho}.{os.getpid()}.tmp"
            with open(tmp, "wb") as f:
                f.write(_get("https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx",
                             timeout=180))
            os.replace(tmp, caminho)
        net = cv2.dnn.readNetFromONNX(caminho)
    except Exception as e:
        print(f"aviso: YOLOX não carregou: {e}", flush=True)
    _YOLOX.append(net)
    return net


def _pessoa_yolox(net, arq, lado=640):
    """Maior confiança de pessoa no quadro (0 se nenhuma): caixa entre 0,8% e 90% da tela (fora: gente minúscula
    lá no fundo da rua e a caixa falsa do tamanho da tela inteira em close de couro)."""
    try:
        import cv2
        import numpy as np
        im = cv2.imread(arq)
        if im is None:
            return 0.0
        h, w = im.shape[:2]
        r = min(lado / h, lado / w)
        pad = np.full((lado, lado, 3), 114, np.uint8)
        pad[:int(h * r), :int(w * r)] = cv2.resize(im, (int(w * r), int(h * r)))
        net.setInput(pad.transpose(2, 0, 1)[None].astype(np.float32))
        o = net.forward()[0]
        grades, passos = [], []
        for s in (8, 16, 32):
            n = lado // s
            yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing="ij")
            grades.append(np.stack((xv, yv), 2).reshape(-1, 2))
            passos.append(np.full((n * n, 1), s))
        st = np.concatenate(passos)
        wh = np.exp(o[:, 2:4]) * st
        area = wh[:, 0] * wh[:, 1] / (r * r) / (w * h)
        conf = o[:, 4] * o[:, 5]  # objeto x classe 0 (person)
        ok = (area >= 0.008) & (area <= 0.9)
        return float(conf[ok].max()) if ok.any() else 0.0
    except Exception:
        return 0.0


def classificar_vistas(banco):
    """Põe em cada trecho de vídeo de carro a "vista" (interior, painel, rodas, frente, traseira, porta_malas,
    motor, estrada, exterior) e confere quadro a quadro (1 por segundo) que só tem carro: quadro com gente, mão,
    paisagem/prédio sem carro ou tela preta corta o trecho (fica o maior pedaço limpo). Cacheado ao lado do quadro."""
    from PIL import Image
    pend = [m for m in banco.values() if m.get("tipo") == "v" and m.get("quadro") and "vista" not in m]
    if not pend:
        return
    for m in pend:
        if not m.get("quadros"):
            m["quadros"] = [[round(m["t"] + m["dur"] / 2, 2), m["quadro"]]]
    faltam = []
    for m in pend:
        cache = m["quadro"] + ".vista2.json"
        if os.path.exists(cache):
            try:
                m["_notas"] = json.load(open(cache))
                continue
            except Exception:
                pass
        faltam.append(m)
    clip = _carregar_clip() if faltam else None
    if clip:
        modelo, prep, txt, nomes, torch, txt_g, nomes_g = clip
        itens = [(m, i) for m in faltam for i in range(len(m["quadros"]))]
        notas = {id(m): [None] * len(m["quadros"]) for m in faltam}
        for i in range(0, len(itens), 32):
            lote = itens[i:i + 32]
            imgs = []
            for m, k in lote:
                try:
                    imgs.append(prep(Image.open(m["quadros"][k][1]).convert("RGB")))
                except Exception:
                    imgs.append(None)
            ok = [k for k, x in enumerate(imgs) if x is not None]
            if not ok:
                continue
            with torch.no_grad():
                f = modelo.encode_image(torch.stack([imgs[k] for k in ok]))
                f = f / f.norm(dim=-1, keepdim=True)
                prob = (100.0 * f @ txt.T).softmax(dim=-1)
                prob_g = (100.0 * f @ txt_g.T).softmax(dim=-1)
            for k, pr, pg in zip(ok, prob, prob_g):
                por_vista, grupo = {}, {}
                for v, pv in zip(nomes, pr.tolist()):
                    por_vista[v] = por_vista.get(v, 0.0) + pv
                for g, pv in zip(nomes_g, pg.tolist()):
                    grupo[g] = grupo.get(g, 0.0) + pv
                m, iq = lote[k]
                notas[id(m)][iq] = {"v": {v: round(p, 3) for v, p in por_vista.items()},
                                    "g": {g: round(p, 3) for g, p in grupo.items()}}
        for m in faltam:
            m["_notas"] = notas[id(m)]
            try:
                json.dump(m["_notas"], open(m["quadro"] + ".vista2.json", "w"))
            except Exception:
                pass
    # gente pelo detector de objetos (YOLOX, COCO "person"): o CLIP dá 0,3-0,45 de "gente" tanto para o
    # apresentador quanto para porta com acabamento; o detector separa (apresentador, mãos no volante,
    # pedestre ao lado do carro) sem pegar close de couro/painel
    yolox = _carregar_yolox() if any("_notas" in m for m in pend) else None
    if yolox is not None:
        for m in pend:
            ns = m.get("_notas")
            if not ns:
                continue
            mudou = False
            for (tq, arq), n in zip(m["quadros"], ns):
                if n is not None and "p" not in n:
                    n["p"] = round(_pessoa_yolox(yolox, arq), 2)
                    mudou = True
            if mudou:
                try:
                    json.dump(ns, open(m["quadro"] + ".vista2.json", "w"))
                except Exception:
                    pass
    else:
        print("ALERTA: sem o detector de pessoas (YOLOX), só o CLIP confere gente", flush=True)
    debug = []
    for k_b, m in list(banco.items()):
        if m.get("tipo") != "v" or "_notas" not in m:
            continue
        ns = m.pop("_notas")
        qs = m["quadros"]
        bons = []
        for (tq, arq), n in zip(qs, ns):
            if not n:
                bons.append(None)  # quadro que não abriu: não decide
                continue
            ruim = None
            if n.get("p", 0) >= PESSOA_LIMITE:
                ruim = "pessoa"
            elif n["g"].get("gente", 0) >= CONFERE_LIMITE:
                ruim = "gente"
            elif n["g"].get("sem_carro", 0) >= CONFERE_LIMITE:
                ruim = "sem_carro"
            elif n["v"].get("fora", 0) >= 0.5:
                ruim = "fora"
            bons.append(ruim)
        if DEBUG_DIR:
            debug.append({"id": k_b, "arquivo": m["arquivo"], "t": m["t"], "dur": m["dur"],
                          "quadros": [{"t": tq, "arq": arq, "ruim": r, **(n or {})} for (tq, arq), n, r in zip(qs, ns, bons)]})
        # maior sequência de quadros limpos; cada quadro cobre o pedaço dele do trecho
        passo = m["dur"] / max(1, len(qs))
        melhor, ini = (0, -1, -1), None
        for i, r in enumerate(bons + ["fim"]):
            if r is None and i < len(bons):
                ini = i if ini is None else ini
                continue
            if ini is not None and i - ini > melhor[0]:
                melhor = (i - ini, ini, i)
            ini = None
        n_ok, a_i, b_i = melhor
        motivos = sorted({r for r in bons if r})
        # folga de 0,3 s do lado que encosta num quadro reprovado (a pessoa entra em quadro antes do segundo cheio)
        folga_a = 0.3 if 0 < a_i else 0.0
        folga_b = 0.3 if 0 <= b_i < len(bons) else 0.0
        if n_ok == 0 or n_ok * passo - folga_a - folga_b < 1.0:
            print(f"trecho fora (não é só o carro: {motivos}): {m['arquivo']} t={m['t']:.1f}", flush=True)
            del banco[k_b]
            continue
        if n_ok < len(bons):
            novo_t = m["t"] + a_i * passo + folga_a
            novo_d = n_ok * passo - folga_a - folga_b
            print(f"trecho cortado ({motivos}): {m['arquivo']} {m['t']:.1f}+{m['dur']:.1f}s -> "
                  f"{novo_t:.1f}+{novo_d:.1f}s", flush=True)
            m["t"], m["dur"] = round(novo_t, 2), round(novo_d, 2)
            qs = qs[a_i:b_i]
            ns = ns[a_i:b_i]
            m["quadros"] = qs
            m["quadro"] = qs[len(qs) // 2][1]
        media = {}
        val = [n for n in ns if n]
        for n in val:
            for v, p in n["v"].items():
                if v != "fora":
                    media[v] = media.get(v, 0.0) + p / len(val)
        if media:
            v, pv = max(media.items(), key=lambda x: x[1])
            m["vista"] = v if pv >= 0.45 else "exterior"
            m["vista_p"] = round(pv, 2)
            m["fora_p"] = round(max(n["v"].get("fora", 0) for n in val), 2)
            m["gente_p"] = round(max(n["g"].get("gente", 0) for n in val), 2)
            m["sem_carro_p"] = round(max(n["g"].get("sem_carro", 0) for n in val), 2)
    cont = {}
    vivos = {id(m) for m in banco.values()}
    for m in pend:
        v = m.get("vista", "?") if id(m) in vivos else "removido"
        cont[v] = cont.get(v, 0) + 1
    print(f"vistas dos trechos de carro: {cont}", flush=True)
    if DEBUG_DIR and debug:
        _DEBUG_ACUM.extend(debug)  # 2ª rodada (busca de mais vídeo) soma à 1ª
        try:
            _folha_debug(_DEBUG_ACUM, DEBUG_DIR)
        except Exception as e:
            print(f"aviso: folha de debug das vistas: {e}", flush=True)
    if clip is None and faltam:
        print("ALERTA: sem CLIP, nada garante que fala de interior/rodas mostra interior/rodas", flush=True)


# ---------------------------------------------------------------- o carro certo na tela (conferência visual)
# O título do vídeo não basta: "Mitsubishi Lancer" trouxe Ralliart, Evolution e o Lancer dos anos 90; "Francfort
# 2015: Kia Sportage" era a geração nova; o vídeo de imprensa "2015 Volvo S60" mostra a perua V60 metade do tempo.
# Cada trecho de exterior é comparado (CLIP, imagem x imagem) com fotos do Commons do carro certo (geração da ficha)
# e com fotos do que costuma aparecer no lugar dele: outras gerações do mesmo modelo, os irmãos da mesma marca no
# mesmo vídeo (S60 x V60) e as versões que confundem (CONFUNDE). Trecho mais parecido com o "errado" sai.
CONFUNDE = {
    "mitsubishi lancer": ["Mitsubishi Lancer Evolution X", "Mitsubishi Lancer Ralliart", "Mitsubishi Lancer Sportback"],
    "volvo s60": ["Volvo V60"],
    "volvo v60": ["Volvo S60", "Volvo XC60"],
    "bmw 118i": ["BMW 1 Series Convertible", "BMW 1 Series Coupe"],
    "peugeot 308 cc": ["Peugeot 308", "Peugeot 308 SW"],
    "mercedes benz cla 200": ["Mercedes-Benz CLA Shooting Brake", "Mercedes-Benz A-Class"],
    "citroen ds5": ["Citroën C4 Cactus", "Citroën DS4"],
    "kia sportage": ["Kia Sorento"],
}
MODELO_MARGEM = 0.012   # parecido com o errado por mais que isso (cosseno, média dos 3 mais parecidos): quadro errado
MODELO_QUADROS = 5      # quadros conferidos por trecho
DEBUG_MODELO = None     # pasta: grava modelo_debug.jpg/.json (teste e preparar)
_REFS = {}              # nome -> (embeddings certos, embeddings errados, rótulos errados)
VISTAS_JULGADAS = {"frente", "traseira", "exterior", "estrada", "rodas"}


def _norm_nome(n):
    import unicodedata
    t = unicodedata.normalize("NFD", str(n).lower())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in t if not unicodedata.combining(c))))


def _commons_fotos(busca, pasta, filtro, n=8, largura=448):
    """Fotos pequenas do Commons (só para comparar, não vão ao ar) cujo título passa no filtro(titulo, sobre)."""
    import hashlib
    import json as _json
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({
        "action": "query", "format": "json", "generator": "search", "gsrsearch": f"{busca} filetype:bitmap",
        "gsrnamespace": 6, "gsrlimit": 50, "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata",
        "iiurlwidth": largura})
    req = urllib.request.Request(f"https://commons.wikimedia.org/w/api.php?{q}", headers={"User-Agent": COMMONS_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = _json.loads(r.read())
    out = []
    pags = sorted((d.get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
    os.makedirs(pasta, exist_ok=True)
    for p in pags:
        ii = (p.get("imageinfo") or [{}])[0]
        titulo = p.get("title", "")
        if not ii or ii.get("mime") not in ("image/jpeg", "image/png", "image/webp") or _RUIM_COMMONS.search(titulo):
            continue
        if _CORRIDA_COMMONS.search(titulo) or re.search(r"interior|cockpit|dashboard|engine|motor|badge|emblem|"
                                                         r"wheel|rim|detail|seat|trunk|kofferraum|innenraum", titulo, re.I):
            continue  # referência é o carro inteiro por fora
        meta = ii.get("extmetadata") or {}
        sobre = re.sub(r"<[^>]+>", " ", " ".join(str((meta.get(k) or {}).get("value", ""))
                                                 for k in ("ImageDescription", "ObjectName")))
        if not filtro(titulo, sobre):
            continue
        url = ii.get("thumburl") or ii.get("url")
        destino = os.path.join(pasta, "ref_" + hashlib.sha1(url.encode()).hexdigest()[:10] + ".jpg")
        try:
            if not os.path.exists(destino):
                req = urllib.request.Request(url, headers={"User-Agent": COMMONS_UA})
                with urllib.request.urlopen(req, timeout=40) as r, open(destino, "wb") as f:
                    f.write(r.read())
        except Exception:
            continue
        out.append((destino, titulo))
        if len(out) >= n:
            break
    return out


def _anos(t):
    return {int(x) for x in re.findall(r"\b(19[5-9]\d|20[0-4]\d)\b", str(t))}


def referencias_carro(nome, pasta, irmaos=()):
    """(fotos do carro certo, fotos do que aparece no lugar dele [(arquivo, rótulo)])."""
    faixa = ANOS_CARRO.get(nome)
    certas, erradas = [], []
    nome_busca = re.sub(r"\b(200|118i)\b", lambda m: {"200": "", "118i": "1 Series"}[m.group(1)], nome).strip()

    def do_modelo(titulo, sobre):
        return carro_no_titulo(nome, titulo) or carro_no_titulo(nome_busca, titulo)

    def certa(titulo, sobre):
        if not do_modelo(titulo, sobre):
            return False
        if faixa and not geracao_ok(nome, _sem_datas(f"{titulo} {sobre}")):
            return False
        return not (faixa and _so_ano_de_virada(nome, titulo, sobre))

    def outra_geracao(titulo, sobre):
        if not do_modelo(titulo, sobre) or not faixa:
            return False
        anos = _anos(titulo)  # só o ano do nome do arquivo: a descrição fala de outras gerações à toa
        return bool(anos) and all(a < faixa[0] - 1 or a > faixa[1] + 1 for a in anos)
    for busca in dict.fromkeys([nome, nome_busca]):
        try:
            certas += [a for a, _ in _commons_fotos(busca, pasta, certa, n=10 - len(certas))]
            erradas += [(a, f"outra geração ({t[5:40]})") for a, t in _commons_fotos(busca, pasta, outra_geracao, n=8)]
        except Exception as e:
            print(f"aviso: referências do Commons de {busca}: {e}", flush=True)
        if len(certas) >= 6:
            break
    for outro in list(CONFUNDE.get(_norm_nome(nome), [])) + list(irmaos):
        try:
            erradas += [(a, outro) for a, _ in _commons_fotos(
                outro, pasta, lambda t, s, o=outro: carro_no_titulo(o, t) and not do_modelo(t, s), n=5)]
        except Exception as e:
            print(f"aviso: referências do Commons de {outro}: {e}", flush=True)
    print(f"conferência visual {nome}: {len(certas)} fotos do carro certo, {len(erradas)} do que confunde "
          f"({sorted({r for _, r in erradas})})", flush=True)
    return certas, erradas


def _embutir(clip, arquivos):
    from PIL import Image
    modelo, prep, torch = clip[0], clip[1], clip[4]
    saida = []
    for i in range(0, len(arquivos), 32):
        imgs = []
        for a in arquivos[i:i + 32]:
            try:
                imgs.append(prep(Image.open(a).convert("RGB")))
            except Exception:
                imgs.append(None)
        ok = [x for x in imgs if x is not None]
        f = None
        if ok:
            with torch.no_grad():
                f = modelo.encode_image(torch.stack(ok))
                f = f / f.norm(dim=-1, keepdim=True)
        k = 0
        for x in imgs:
            if x is None:
                saida.append(None)
            else:
                saida.append(f[k])
                k += 1
    return saida


def conferir_modelo(banco, nomes_por_chave, pasta_refs, debug_dir=None):
    """Tira do banco os trechos de vídeo que mostram outro carro (outra geração, outra carroceria, versão de rali).
    Vídeo em que a maioria dos trechos de exterior é de outro carro sai inteiro (o interior dele também)."""
    clip = _carregar_clip()
    if not clip:
        print("ALERTA: sem CLIP, a conferência visual do modelo não rodou", flush=True)
        return
    torch = clip[4]
    todos = list(ANOS_CARRO) or list(nomes_por_chave.values())
    linhas_debug = []
    for chave, nome in nomes_por_chave.items():
        trechos = [(k, m) for k, m in banco.items() if m.get("jogo") == chave and m.get("tipo") == "v" and m.get("quadros")]
        if not trechos:
            continue
        if nome not in _REFS:
            marca = _norm_nome(nome).split()[:1]
            irmaos = [o for o in todos if o != nome and _norm_nome(o).split()[:1] == marca]
            certas, erradas = referencias_carro(nome, os.path.join(pasta_refs, chave), irmaos)
            ec = [e for e in _embutir(clip, certas) if e is not None]
            ee = [(e, r) for e, (_, r) in zip(_embutir(clip, [a for a, _ in erradas]), erradas) if e is not None]
            _REFS[nome] = (torch.stack(ec) if len(ec) >= 3 else None,
                           torch.stack([e for e, _ in ee]) if ee else None, [r for _, r in ee])
        ref_c, ref_e, rot_e = _REFS[nome]
        if ref_c is None or ref_e is None:
            print(f"conferência visual {nome}: poucas fotos de referência — não conferido", flush=True)
            continue
        julgar = [(k, m) for k, m in trechos if m.get("vista") in VISTAS_JULGADAS]
        quadros = []
        for k, m in julgar:
            qs = m["quadros"]
            passo = max(1, len(qs) // MODELO_QUADROS)
            quadros += [(k, q[1]) for q in qs[::passo][:MODELO_QUADROS]]
        embs = _embutir(clip, [a for _, a in quadros])
        por_trecho = {}
        for (k, arq), e in zip(quadros, embs):
            if e is None:
                continue
            sc = (ref_c @ e).topk(min(3, len(ref_c))).values.mean().item()
            se_all = ref_e @ e
            top = se_all.topk(min(3, len(se_all)))
            se = top.values.mean().item()
            quem = rot_e[top.indices[0].item()]
            por_trecho.setdefault(k, []).append((sc, se, quem, arq))
        por_arquivo = {}
        fora = set()
        for k, notas in por_trecho.items():
            errados = [n for n in notas if n[1] - n[0] > MODELO_MARGEM]
            ruim = len(errados) * 2 >= len(notas)
            arq = banco[k]["arquivo"]
            por_arquivo.setdefault(arq, []).append(ruim)
            if ruim:
                fora.add(k)
            if debug_dir:
                meio = notas[len(notas) // 2]
                linhas_debug.append((nome, k, meio[3], ruim, sum(n[0] for n in notas) / len(notas),
                                     sum(n[1] for n in notas) / len(notas), errados[0][2] if errados else ""))
        for arq, vs in por_arquivo.items():
            if len(vs) >= 3 and sum(vs) / len(vs) >= 0.6:
                antes = len(fora)
                fora |= {k for k, m in trechos if m["arquivo"] == arq}
                print(f"conferência visual {nome}: vídeo {arq} inteiro fora ({sum(vs)}/{len(vs)} trechos de outro "
                      f"carro; +{len(fora) - antes} de interior)", flush=True)
        for k in fora:
            m = banco.pop(k, None)
            if m:
                print(f"trecho fora (outro carro no lugar do {nome}): {m['arquivo']} t={m['t']:.1f}", flush=True)
        print(f"conferência visual {nome}: {len(fora)} de {len(trechos)} trechos fora "
              f"({len(julgar)} de exterior conferidos)", flush=True)
    if debug_dir and linhas_debug:
        try:
            _folha_modelo(linhas_debug, debug_dir)
        except Exception as e:
            print(f"aviso: folha da conferência visual: {e}", flush=True)


def _folha_modelo(linhas, pasta):
    from PIL import Image, ImageDraw
    tw, th, col = 240, 135, 12
    linhas = linhas[:1200]
    folha = Image.new("RGB", (col * tw, max(1, (len(linhas) + col - 1) // col) * th), (0, 0, 0))
    for i, (nome, k, arq, ruim, sc, se, quem) in enumerate(linhas):
        try:
            im = Image.open(arq).convert("RGB").resize((tw, th))
        except Exception:
            continue
        dr = ImageDraw.Draw(im)
        dr.rectangle([0, 0, tw, 26], fill=(200, 20, 20) if ruim else (0, 0, 0))
        dr.text((2, 1), f"{nome[:22]} {'FORA' if ruim else 'ok'}", fill="white")
        dr.text((2, 13), f"c{sc:.3f} e{se:.3f} {quem[:18]}", fill="yellow")
        folha.paste(im, ((i % col) * tw, (i // col) * th))
    folha.save(os.path.join(pasta, "modelo_debug.jpg"), quality=78)
    with open(os.path.join(pasta, "modelo_debug.json"), "w", encoding="utf-8") as f:
        json.dump([{"carro": n, "id": k, "fora": r, "certo": round(a, 4), "errado": round(b, 4), "parece": q}
                   for n, k, _, r, a, b, q in linhas], f, ensure_ascii=False)


def _folha_debug(debug, pasta):
    """Teste: vistas_debug.json (nota de cada quadro) + vistas_debug.jpg (quadros reprovados em vermelho)."""
    from PIL import Image, ImageDraw
    json.dump(debug, open(os.path.join(pasta, "vistas_debug.json"), "w"), ensure_ascii=False)
    quadros = []
    for d in debug:  # reprovados + o do meio de cada trecho (a folha inteira ficaria enorme)
        qs = [q for q in d["quadros"] if q.get("g")]
        for i, q in enumerate(qs):
            if q.get("ruim") or i == len(qs) // 2:
                quadros.append((d["id"], q))
    quadros = quadros[:1600]
    tw, th, col = 192, 108, 16
    linhas = (len(quadros) + col - 1) // col
    folha = Image.new("RGB", (col * tw, max(1, linhas) * th), (0, 0, 0))
    for i, (ident, q) in enumerate(quadros):
        try:
            im = Image.open(q["arq"]).convert("RGB").resize((tw, th))
        except Exception:
            continue
        dr = ImageDraw.Draw(im)
        v = max(((k, p) for k, p in q["v"].items() if k != "fora"), key=lambda x: x[1])[0]
        txt = f"{ident[:14]} {q['t']:.0f}s {v[:6]}"
        txt2 = f"g{q['g'].get('gente', 0):.2f} s{q['g'].get('sem_carro', 0):.2f} f{q['v'].get('fora', 0):.2f}"
        cor = (220, 30, 30) if q.get("ruim") else (0, 0, 0)
        dr.rectangle([0, 0, tw, 24], fill=cor)
        dr.text((2, 1), txt, fill="white")
        dr.text((2, 12), txt2, fill="yellow")
        folha.paste(im, ((i % col) * tw, (i // col) * th))
    folha.save(os.path.join(pasta, "vistas_debug.jpg"), quality=70)


def segundos_de_video(banco, chave):
    return sum(m.get("dur", 0) for m in banco.values() if m.get("jogo") == chave and m["tipo"] == "v")


def sprite(banco, pasta_raw, destino, col=10, tw=108, th=192):
    """Uma imagem única com a miniatura vertical de cada mídia (a tela usa como sprite CSS)."""
    from tempfile import mkdtemp
    from PIL import Image
    tmp = mkdtemp()
    ids = list(banco)
    linhas = max(1, (len(ids) + col - 1) // col)
    folha = Image.new("RGB", (col * tw, linhas * th), (13, 16, 19))
    for k, mid in enumerate(ids):
        m = banco[mid]
        src = os.path.join(pasta_raw, m["arquivo"])
        out = os.path.join(tmp, f"{k:04d}.jpg")
        vf = f"crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale={tw}:{th}"
        if m["tipo"] == "v":
            ffmpeg("-ss", m["t"] + min(m["dur"] / 2, 1.0), "-i", src, "-frames:v", 1, "-vf", vf, "-q:v", 4, out)
        else:
            rc = m.get("recorte")
            pre = f"crop=iw:ih*{rc[1] - rc[0]:.4f}:0:ih*{rc[0]:.4f}," if rc else ""
            ffmpeg("-i", src, "-frames:v", 1, "-vf", pre + vf, "-q:v", 4, out)
        with Image.open(out) as im:
            folha.paste(im.convert("RGB").resize((tw, th)), ((k % col) * tw, (k // col) * th))
        m["sprite"] = k
    folha.save(destino, quality=80)
    return {"colunas": col, "largura": tw, "altura": th}


# ---------------------------------------------------------------- Wikimedia Commons (licença livre)

COMMONS_UA = "BrutoNarrado/1.0 (https://bruto-nu.vercel.app; github.com/daniloalanm-hash)"
_RUIM_COMMONS = re.compile(r"logo|icon|map|flag|diagram|chart|screenshot|svg|signature|coat.of.arms|seal|"
                           r"wordmark|banner|button|symbol|motherboard|teardown|disassembl|pcb|inside|walk.of.fame|star.on|"
                           r"hollywood.star|grave|tomb|plaque|statue|autograph|wax|museum|sign\b|poster|"
                           r"\.pdf|\.tif", re.I)
_CORRIDA_COMMONS = re.compile(r"\b(dkr|dakar|rally|rallye|wrc|rx|concept|conceito|prototype|prot[oó]tipo|"
                              r"race|racing|corrida|touring car|btcc|tcr|gt3|gt4|cup|trophy|safety car|police|pol[ií]cia|"
                              r"ambulance|taxi|t[aá]xi|wreck|crash|interior|engine)\b", re.I)
_GENERICAS = {"console", "the", "de", "do", "da", "of", "photo", "foto", "headquarters", "sede", "office", "logo",
              "and", "e", "game", "games", "event", "evento"}


def _fundo_liso(arq):
    """Foto de produto (fundo branco/liso): mostra inteira sobre fundo desfocado em vez de recortar."""
    try:
        import numpy as np
        from PIL import Image
        with Image.open(arq) as im:
            a = np.asarray(im.convert("L").resize((200, 120)), dtype=float)
        borda = np.concatenate([a[:6].ravel(), a[-6:].ravel(), a[:, :6].ravel(), a[:, -6:].ravel()])
        return bool(borda.std() < 12 and (borda.mean() > 225 or borda.mean() < 25))
    except Exception:
        return False


def baixar_commons(entrada, pasta):
    """Re-render sem cache: baixa de novo a foto do Commons pela URL guardada no banco."""
    import urllib.request
    destino = os.path.join(pasta, entrada["arquivo"])
    if os.path.exists(destino) or not entrada.get("url"):
        return
    bruto = destino + ".orig"
    req = urllib.request.Request(entrada["url"], headers={"User-Agent": COMMONS_UA})
    with urllib.request.urlopen(req, timeout=40) as r, open(bruto, "wb") as f:
        f.write(r.read())
    ffmpeg("-i", bruto, "-frames:v", 1, "-q:v", 2, destino)
    os.remove(bruto)


# console falado de um jeito ("PS1", "Mega Drive") e buscado de outro: foto clássica de cada um (títulos do
# Commons conferidos em tempo de execução; se não existir mais, cai na busca normal)
CONSOLES = [
    (r"\b(ps ?1|ps ?one|psx|playstation ?1|playstation one|primeiro playstation)\b|^playstation$",
     ["File:PSX-Console-wController.jpg", "File:PlayStation-SCPH-1000-with-Controller.jpg"], "PlayStation 1"),
    (r"\b(ps ?2|playstation ?2)\b", ["File:PS2-Fat-Console-Set.jpg", "File:PS2-Versions.jpg"], "PlayStation 2"),
    (r"\b(ps ?3|playstation ?3)\b", ["File:Sony-PlayStation-3-2001A-wController-L.jpg"], "PlayStation 3"),
    (r"\b(ps ?4|playstation ?4)\b", ["File:PS4-Console-wDS4.jpg"], "PlayStation 4"),
    (r"\b(ps ?5|playstation ?5)\b", ["File:PlayStation 5 and DualSense with transparent background.png"], "PlayStation 5"),
    (r"\b(psp)\b", ["File:Psp-1000.jpg"], "PSP"),
    (r"\b(ps vita|playstation vita)\b", ["File:PlayStation-Vita-1101-FL.jpg"], "PS Vita"),
    (r"\b(mega ?drive|genesis)\b", ["File:Sega-Genesis-Mod1-Set.jpg", "File:Sega-Mega-Drive-JP-Mk1-Console-Set.jpg"], "Mega Drive"),
    (r"\b(dreamcast)\b", ["File:Dreamcast-Console-Set.jpg"], "Dreamcast"),
    (r"\b(saturn)\b", ["File:Sega-Saturn-Console-Set-Mk1.jpg"], "Sega Saturn"),
    (r"\b(super nintendo|snes)\b", ["File:SNES-Mod1-Console-Set.jpg"], "Super Nintendo"),
    (r"\b(nintendo 64|n64)\b", ["File:N64-Console-Set.jpg"], "Nintendo 64"),
    (r"\b(gamecube)\b", ["File:GameCube-Set.jpg"], "GameCube"),
    (r"\b(nes|nintendinho)\b", ["File:NES-Console-Set.jpg"], "NES"),
    (r"\bwii u\b", ["File:Wii U Console and Gamepad.png"], "Wii U"),
    (r"\bwii\b", ["File:Wii-console.jpg"], "Wii"),
    (r"\b(game boy)\b", ["File:Game-Boy-FL.jpg"], "Game Boy"),
    (r"\b(xbox 360)\b", ["File:Xbox-360-Pro-wController.jpg"], "Xbox 360"),
    (r"\b(xbox one)\b", ["File:Microsoft-Xbox-One-Console-wController-FL.jpg"], "Xbox One"),
    (r"^(xbox|xbox original|primeiro xbox)$", ["File:Xbox-console.jpg"], "Xbox"),
]


def console_do_termo(termo, texto=""):
    """(títulos, nome) da foto clássica do console citado no termo — ou no texto falado do tópico."""
    alvos = [str(termo or "").lower().strip()]
    if re.fullmatch(r"(sony )?playstation|xbox|microsoft xbox|nintendo|sega|console", alvos[0]):
        alvos.append(str(texto or "").lower())  # marca genérica: o texto falado diz qual console
    for alvo in alvos:
        for rx, titulos, nome in CONSOLES:
            if alvo and re.search(rx, alvo):
                return titulos, nome
    return None


def _commons_por_titulo(titulos, pasta, largura=1600):
    import json as _json
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({"action": "query", "format": "json", "titles": "|".join(titulos),
                                "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime", "iiurlwidth": largura})
    req = urllib.request.Request(f"https://commons.wikimedia.org/w/api.php?{q}", headers={"User-Agent": COMMONS_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = _json.loads(r.read())
    pags = {p.get("title"): p for p in (d.get("query") or {}).get("pages", {}).values() if p.get("imageinfo")}
    return [pags[t] for t in titulos if t in pags]


def _sem_datas(sobre):
    """Texto do Commons sem as datas da FOTO ("2019 in France", "taken on 2019-05-03"): o ano que sobra é o
    do modelo ("2018 Citroën C4 Cactus", "Ford Territory (2018–2022)")."""
    t = re.sub(r"<[^>]+>", " ", str(sobre))
    t = re.sub(r"\b(19|20)\d\d[-/.]\d{1,2}([-/.]\d{1,2})?\b", " ", t)
    t = re.sub(r"\b\d{1,2}[-/.]\d{1,2}[-/.](19|20)\d\d\b", " ", t)
    t = re.sub(r"\b(19|20)\d\d\s+(in|at|on)\b", " ", t, flags=re.I)
    t = re.sub(r"\((19|20)\d\d\)\s*\(\d{6,}\)", " ", t)  # upload do Flickr: "(2019) (53950371681)" = ano da foto
    t = re.sub(r"(taken|photographed|uploaded|photos?|pictures?|images?)\s+(on|in|from|of)?\s*(19|20)\d\d", " ", t,
               flags=re.I)
    t = re.sub(r"\b(january|february|march|april|may|june|july|august|september|october|november|december)"
               r"\s+(\d{1,2},?\s+)?(19|20)\d\d", " ", t, flags=re.I)
    return t


def imagens_commons(termo, pasta, n=3, largura=1600, texto="", geracao=None):
    """Fotos com licença livre do Wikimedia Commons (console, pessoa, empresa, evento).
    Devolve entradas de banco com autor/licença para crédito."""
    import hashlib
    import json as _json
    import urllib.parse
    import urllib.request
    q = urllib.parse.urlencode({
        "action": "query", "format": "json", "generator": "search", "gsrsearch": f"{termo} filetype:bitmap",
        "gsrnamespace": 6, "gsrlimit": 20, "prop": "imageinfo", "iiprop": "url|size|extmetadata|mime",
        "iiurlwidth": largura})
    req = urllib.request.Request(f"https://commons.wikimedia.org/w/api.php?{q}", headers={"User-Agent": COMMONS_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = _json.loads(r.read())
    console = console_do_termo(termo, texto)
    if console:
        try:
            fixas = _commons_por_titulo(console[0], pasta, largura)
        except Exception:
            fixas = []
        if fixas:  # foto clássica do console certo: dispensa a busca (que trazia PSP/câmera para "PS1")
            d = {"query": {"pages": {str(i): dict(p, index=i) for i, p in enumerate(fixas)}}}
            termo = " ".join(re.findall(r"[a-z0-9]+", fixas[0]["title"].lower().replace("file:", ""))[:3])
        else:
            termo = console[1]  # sem a foto clássica: busca pelo nome completo (nada de console errado)
    palavras = [w for w in re.findall(r"[a-z0-9]+", termo.lower()) if w not in _GENERICAS]

    def extras(p):  # arquivo cujo nome é só o que foi pedido ("Xbox Series X.png") vem primeiro
        tok = set(re.findall(r"[a-z0-9]+", p.get("title", "").lower().replace("_", " ")))
        return len(tok - set(palavras) - {"file", "jpg", "jpeg", "png", "webp"})
    pags = sorted((d.get("query") or {}).get("pages", {}).values(),
                  key=lambda p: (min(extras(p), 4), p.get("index", 99)))
    out = []
    for p in pags:
        ii = (p.get("imageinfo") or [{}])[0]
        titulo = p.get("title", "")
        if not ii or ii.get("mime") not in ("image/jpeg", "image/png", "image/webp") or _RUIM_COMMONS.search(titulo):
            continue
        if ii.get("width", 0) < 900 or ii.get("height", 0) < 600:
            continue
        tok = set(re.findall(r"[a-z0-9]+", titulo.lower().replace("_", " ")))
        # TODAS as palavras específicas no nome do arquivo ("Xbox Series X" não aceita foto do Xbox antigo)
        if not palavras or not all(w in tok or (len(w) > 3 and w in titulo.lower()) for w in palavras):
            continue
        meta = ii.get("extmetadata") or {}
        # o nome do arquivo engana ("Ridley Scott.jpg" é a estrela da Calçada da Fama): olha descrição e categorias
        sobre = " ".join(str((meta.get(k) or {}).get("value", "")) for k in ("ImageDescription", "Categories", "ObjectName"))
        if _RUIM_COMMONS.search(re.sub(r"<[^>]+>", " ", sobre)):
            continue
        if geracao and _CORRIDA_COMMONS.search(titulo):
            continue  # carro de rali/conceito/corrida com o nome do modelo ("3008 DKR"): não é o carro da rua
        if geracao and not geracao_ok(geracao, _sem_datas(f"{titulo} {sobre}")):
            continue  # carro: foto da geração certa (o C4 Cactus 2014 entrava no lugar do 2018+)
        if geracao and _so_ano_de_virada(geracao, titulo, sobre):
            continue  # "Peugeot 3008 Allure 2016.jpg" era o 3008 antigo (minivan): o ano de virada tem as duas gerações
        lic = (meta.get("LicenseShortName") or {}).get("value", "")
        if not re.search(r"CC|Public domain|PD", lic, re.I):
            continue
        url = ii.get("thumburl") or ii.get("url")
        h = hashlib.sha1(url.encode()).hexdigest()[:10]
        destino = os.path.join(pasta, f"commons_{h}.jpg")
        try:
            if not os.path.exists(destino):
                bruto = destino + ".orig"
                req = urllib.request.Request(url, headers={"User-Agent": COMMONS_UA})
                with urllib.request.urlopen(req, timeout=40) as r, open(bruto, "wb") as f:
                    f.write(r.read())
                ffmpeg("-i", bruto, "-frames:v", 1, "-q:v", 2, destino)
                os.remove(bruto)
        except Exception as e:
            print(f"aviso: commons {titulo}: {e}", flush=True)
            continue
        autor = re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value", "")).strip()[:80]
        out.append({"tipo": "i", "jogo": "commons", "arquivo": os.path.basename(destino), "url": url,
                    "encaixar": True,
                    "credito": f"{autor} / {lic} / Wikimedia Commons".strip(" /"), "titulo": titulo, "termo": termo})
        if len(out) >= n:
            break
    print(f"commons '{termo}': {[x['titulo'] for x in out]}", flush=True)
    return out
