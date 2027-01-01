"""Names, times and sizes as people read them; what a file name says; languages."""
import os, re
from functools import lru_cache


VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".webm", ".ts", ".wmv"}
EPISODE_RE = re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})")


@lru_cache(8192)
def natural(s):
    """Sorts 2 before 10."""
    return tuple(int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s))


@lru_cache(8192)
def pretty_name(path):
    """'Enola.Holmes.3.2026.1080p.WEBRip...mkv' -> 'Enola Holmes 3 (2026)'."""
    stem = os.path.splitext(os.path.basename(path))[0]
    words = re.split(r"[ ._]+", stem)
    out, year = [], None
    for w in words:
        if re.fullmatch(r"(19|20)\d\d", w) and out:
            year = w
            break
        if re.fullmatch(r"(?i)\d{3,4}p|[Ss]\d+[Ee]\d+.*|web(rip|-?dl)?|bluray|hdtv|x26[45]|hevc", w):
            ep = EPISODE_RE.search(w)
            if ep:
                out.append(f"S{int(ep[1]):02d}E{int(ep[2]):02d}")
            break
        out.append(w)
    name = " ".join(out) or stem
    return f"{name} ({year})" if year else name


def fmt_time(t):
    t = int(t or 0)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def clean(name):
    return re.sub(r'[\\/:*?"<>|]+', " ", name or "").strip(" .") or "Untitled"


def same_lang(a, b):
    if not a or not b:
        return False
    return a == b or LANG_NAMES.get(a, a) == LANG_NAMES.get(b, b)


# Everything the phone page does, from the remote, for when the phone is out (2026-10-10).
# Drawn by mpv (osd-overlay, ASS) over the black screen or the film. Open: ↑/↓ on the
# blank screen, or 5 / hold OK ~2 s while playing; 5 again closes it. Back goes up a level; the menu takes only
# arrows, OK, Back and numbers — colour and media keys keep their usual jobs.

# Every code a track or OpenSubtitles may use for a language (ISO 639-1, 639-2 T and B)
LANG_NAMES = {code: name for name, codes in {
    "Albanian": "sqi alb sq", "Arabic": "ara ar", "Armenian": "hye arm hy", "Azerbaijani": "aze az", "Basque": "eus baq eu",
    "Bengali": "ben bn", "Bosnian": "bos bs", "Bulgarian": "bul bg", "Burmese": "mya bur my", "Catalan": "cat ca",
    "Chinese": "zho chi zh", "Chinese (bilingual)": "zhe", "Chinese (traditional)": "zht", "Croatian": "hrv hr",
    "Czech": "ces cze cs", "Danish": "dan da", "Dutch": "nld dut nl", "English": "eng en", "Esperanto": "epo eo",
    "Estonian": "est et", "Finnish": "fin fi", "French": "fra fre fr", "Galician": "glg gl", "Georgian": "kat geo ka",
    "German": "deu ger de", "Greek": "ell gre el", "Hebrew": "heb he", "Hindi": "hin hi", "Hungarian": "hun hu",
    "Icelandic": "isl ice is", "Indonesian": "ind id", "Italian": "ita it", "Japanese": "jpn ja", "Kannada": "kan kn",
    "Kazakh": "kaz kk", "Khmer": "khm km", "Korean": "kor ko", "Kurdish": "kur ku", "Latvian": "lav lv",
    "Lithuanian": "lit lt", "Macedonian": "mkd mac mk", "Malay": "msa may ms", "Malayalam": "mal ml", "Mongolian": "mon mn",
    "Montenegrin": "mne cnr", "Norwegian": "nor nob nno no nb nn", "Persian": "fas per fa", "Polish": "pol pl",
    "Portuguese": "por pt", "Portuguese (BR)": "pob", "Romanian": "ron rum ro", "Russian": "rus ru", "Serbian": "srp scc sr",
    "Sinhala": "sin si", "Slovak": "slk slo sk", "Slovenian": "slv sl", "Spanish": "spa es", "Spanish (EU)": "spn",
    "Spanish (LA)": "spl", "Swahili": "swa sw", "Swedish": "swe sv", "Tagalog": "tgl tl", "Tamil": "tam ta",
    "Telugu": "tel te", "Thai": "tha th", "Turkish": "tur tr", "Ukrainian": "ukr uk", "Urdu": "urd ur",
    "Uzbek": "uzb uz", "Vietnamese": "vie vi"}.items() for code in codes.split()}


def ass_text(t):
    t = re.sub(r"\s+", " ", str(t))
    return t.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def ep_code(e):
    return f"S{e['season']}E{e['episode']:02d}"


def fmt_size(n):
    return f"{n / 1e9:.1f} GB" if n and n >= 1e9 else f"{n / 1e6:.0f} MB" if n else ""
