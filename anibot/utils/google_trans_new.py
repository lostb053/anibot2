# author LuShan (cleaned & hardened for Python 3.13+)
# version : 1.1.9

"""Minimal Google Translate client (vendored google_trans_new) for PREFERRED_LANGUAGE.

It calls the translate.google.* web endpoint with blocking `requests`, so callers
run it in a worker thread (see `data_parser._core._translate_if_configured`).
"""

import json
import logging
import random
import threading
from urllib.parse import quote

import requests

LANGUAGES = {
    'af': 'afrikaans',
    'sq': 'albanian',
    'am': 'amharic',
    'ar': 'arabic',
    'hy': 'armenian',
    'az': 'azerbaijani',
    'eu': 'basque',
    'be': 'belarusian',
    'bn': 'bengali',
    'bs': 'bosnian',
    'bg': 'bulgarian',
    'ca': 'catalan',
    'ceb': 'cebuano',
    'ny': 'chichewa',
    'zh-cn': 'chinese (simplified)',
    'zh-tw': 'chinese (traditional)',
    'co': 'corsican',
    'hr': 'croatian',
    'cs': 'czech',
    'da': 'danish',
    'nl': 'dutch',
    'en': 'english',
    'eo': 'esperanto',
    'et': 'estonian',
    'tl': 'filipino',
    'fi': 'finnish',
    'fr': 'french',
    'fy': 'frisian',
    'gl': 'galician',
    'ka': 'georgian',
    'de': 'german',
    'el': 'greek',
    'gu': 'gujarati',
    'ht': 'haitian creole',
    'ha': 'hausa',
    'haw': 'hawaiian',
    'iw': 'hebrew',
    'he': 'hebrew',
    'hi': 'hindi',
    'hmn': 'hmong',
    'hu': 'hungarian',
    'is': 'icelandic',
    'ig': 'igbo',
    'id': 'indonesian',
    'ga': 'irish',
    'it': 'italian',
    'ja': 'japanese',
    'jw': 'javanese',
    'kn': 'kannada',
    'kk': 'kazakh',
    'km': 'khmer',
    'ko': 'korean',
    'ku': 'kurdish (kurmanji)',
    'ky': 'kyrgyz',
    'lo': 'lao',
    'la': 'latin',
    'lv': 'latvian',
    'lt': 'lithuanian',
    'lb': 'luxembourgish',
    'mk': 'macedonian',
    'mg': 'malagasy',
    'ms': 'malay',
    'ml': 'malayalam',
    'mt': 'maltese',
    'mi': 'maori',
    'mr': 'marathi',
    'mn': 'mongolian',
    'my': 'myanmar (burmese)',
    'ne': 'nepali',
    'no': 'norwegian',
    'or': 'odia',
    'ps': 'pashto',
    'fa': 'persian',
    'pl': 'polish',
    'pt': 'portuguese',
    'pa': 'punjabi',
    'ro': 'romanian',
    'ru': 'russian',
    'sm': 'samoan',
    'gd': 'scots gaelic',
    'sr': 'serbian',
    'st': 'sesotho',
    'sn': 'shona',
    'sd': 'sindhi',
    'si': 'sinhala',
    'sk': 'slovak',
    'sl': 'slovenian',
    'so': 'somali',
    'es': 'spanish',
    'su': 'sundanese',
    'sw': 'swahili',
    'sv': 'swedish',
    'tg': 'tajik',
    'ta': 'tamil',
    'tt': 'tatar',
    'te': 'telugu',
    'th': 'thai',
    'tr': 'turkish',
    'tk': 'turkmen',
    'uk': 'ukrainian',
    'ur': 'urdu',
    'ug': 'uyghur',
    'uz': 'uzbek',
    'vi': 'vietnamese',
    'cy': 'welsh',
    'xh': 'xhosa',
    'yi': 'yiddish',
    'yo': 'yoruba',
    'zu': 'zulu',
}

_LANGUAGE_NAME_TO_CODE = {name: code for code, name in LANGUAGES.items()}

DEFAULT_SERVICE_URLS = (
    'translate.google.ac', 'translate.google.ad', 'translate.google.ae',
    'translate.google.al', 'translate.google.am', 'translate.google.as',
    'translate.google.at', 'translate.google.az', 'translate.google.ba',
    'translate.google.be', 'translate.google.bf', 'translate.google.bg',
    'translate.google.bi', 'translate.google.bj', 'translate.google.bs',
    'translate.google.bt', 'translate.google.by', 'translate.google.ca',
    'translate.google.cat', 'translate.google.cc', 'translate.google.cd',
    'translate.google.cf', 'translate.google.cg', 'translate.google.ch',
    'translate.google.ci', 'translate.google.cl', 'translate.google.cm',
    'translate.google.cn', 'translate.google.co.ao', 'translate.google.co.bw',
    'translate.google.co.ck', 'translate.google.co.cr', 'translate.google.co.id',
    'translate.google.co.il', 'translate.google.co.in', 'translate.google.co.jp',
    'translate.google.co.ke', 'translate.google.co.kr', 'translate.google.co.ls',
    'translate.google.co.ma', 'translate.google.co.mz', 'translate.google.co.nz',
    'translate.google.co.th', 'translate.google.co.tz', 'translate.google.co.ug',
    'translate.google.co.uk', 'translate.google.co.uz', 'translate.google.co.ve',
    'translate.google.co.vi', 'translate.google.co.za', 'translate.google.co.zm',
    'translate.google.co.zw', 'translate.google.co', 'translate.google.com.af',
    'translate.google.com.ag', 'translate.google.com.ai', 'translate.google.com.ar',
    'translate.google.com.au', 'translate.google.com.bd', 'translate.google.com.bh',
    'translate.google.com.bn', 'translate.google.com.bo', 'translate.google.com.br',
    'translate.google.com.bz', 'translate.google.com.co', 'translate.google.com.cu',
    'translate.google.com.cy', 'translate.google.com.do', 'translate.google.com.ec',
    'translate.google.com.eg', 'translate.google.com.et', 'translate.google.com.fj',
    'translate.google.com.gh', 'translate.google.com.gi', 'translate.google.com.gt',
    'translate.google.com.hk', 'translate.google.com.jm', 'translate.google.com.kh',
    'translate.google.com.kw', 'translate.google.com.lb', 'translate.google.com.lc',
    'translate.google.com.ly', 'translate.google.com.mm', 'translate.google.com.mt',
    'translate.google.com.mx', 'translate.google.com.my', 'translate.google.com.na',
    'translate.google.com.ng', 'translate.google.com.ni', 'translate.google.com.np',
    'translate.google.com.om', 'translate.google.com.pa', 'translate.google.com.pe',
    'translate.google.com.pg', 'translate.google.com.ph', 'translate.google.com.pk',
    'translate.google.com.pr', 'translate.google.com.py', 'translate.google.com.qa',
    'translate.google.com.sa', 'translate.google.com.sb', 'translate.google.com.sg',
    'translate.google.com.sl', 'translate.google.com.sv', 'translate.google.com.tj',
    'translate.google.com.tr', 'translate.google.com.tw', 'translate.google.com.ua',
    'translate.google.com.uy', 'translate.google.com.vc', 'translate.google.com.vn',
    'translate.google.com', 'translate.google.cv', 'translate.google.cx',
    'translate.google.cz', 'translate.google.de', 'translate.google.dj',
    'translate.google.dk', 'translate.google.dm', 'translate.google.dz',
    'translate.google.ee', 'translate.google.es', 'translate.google.eu',
    'translate.google.fi', 'translate.google.fm', 'translate.google.fr',
    'translate.google.ga', 'translate.google.ge', 'translate.google.gf',
    'translate.google.gg', 'translate.google.gl', 'translate.google.gm',
    'translate.google.gp', 'translate.google.gr', 'translate.google.gy',
    'translate.google.hn', 'translate.google.hr', 'translate.google.ht',
    'translate.google.hu', 'translate.google.ie', 'translate.google.im',
    'translate.google.io', 'translate.google.iq', 'translate.google.is',
    'translate.google.it', 'translate.google.je', 'translate.google.jo',
    'translate.google.kg', 'translate.google.ki', 'translate.google.kz',
    'translate.google.la', 'translate.google.li', 'translate.google.lk',
    'translate.google.lt', 'translate.google.lu', 'translate.google.lv',
    'translate.google.md', 'translate.google.me', 'translate.google.mg',
    'translate.google.mk', 'translate.google.ml', 'translate.google.mn',
    'translate.google.ms', 'translate.google.mu', 'translate.google.mv',
    'translate.google.mw', 'translate.google.ne', 'translate.google.nf',
    'translate.google.nl', 'translate.google.no', 'translate.google.nr',
    'translate.google.nu', 'translate.google.pl', 'translate.google.pn',
    'translate.google.ps', 'translate.google.pt', 'translate.google.ro',
    'translate.google.rs', 'translate.google.ru', 'translate.google.rw',
    'translate.google.sc', 'translate.google.se', 'translate.google.sh',
    'translate.google.si', 'translate.google.sk', 'translate.google.sm',
    'translate.google.sn', 'translate.google.so', 'translate.google.sr',
    'translate.google.st', 'translate.google.td', 'translate.google.tg',
    'translate.google.tk', 'translate.google.tl', 'translate.google.tm',
    'translate.google.tn', 'translate.google.to', 'translate.google.tt',
    'translate.google.us', 'translate.google.vg', 'translate.google.vu',
    'translate.google.ws',
)

log = logging.getLogger(__name__)
log.addHandler(logging.NullHandler())

URLS_SUFFIX = [
    url.strip().removeprefix("translate.google.") for url in DEFAULT_SERVICE_URLS
]
URL_SUFFIX_DEFAULT = "com"

_GOOGLE_TTS_RPC = ("MkEWBc",)
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def _normalize_lang(code) -> str:
    """Resolve a language code or full language name into a valid code, or 'auto'."""
    if not code:
        return "auto"
    norm = str(code).strip().lower()
    if norm in LANGUAGES:
        return norm
    if norm in _LANGUAGE_NAME_TO_CODE:
        return _LANGUAGE_NAME_TO_CODE[norm]
    return "auto"


def _extract_pronunciation(parsed_root) -> tuple:
    try:
        pronounce_src = parsed_root[0][0]
    except (IndexError, TypeError, KeyError):
        pronounce_src = None
    try:
        pronounce_tgt = parsed_root[1][0][0][1]
    except (IndexError, TypeError, KeyError):
        pronounce_tgt = None
    return pronounce_src, pronounce_tgt


class GoogleNewTransError(Exception):
    """Exception that uses request/response context to present a meaningful error message."""

    def __init__(self, msg=None, **kwargs):
        self.translator = kwargs.pop("translator", kwargs.pop("tts", None))
        self.rsp = kwargs.pop("response", None)
        if msg:
            self.msg = msg
        elif self.translator is not None:
            self.msg = self.infer_msg(self.translator, self.rsp)
        else:
            self.msg = None
        super().__init__(self.msg)

    def infer_msg(self, translator, rsp=None) -> str:
        """Build a diagnostic error string from translator state and HTTP response."""
        if rsp is None:
            return "Failed to connect. Probable cause: timeout"

        status = getattr(rsp, "status_code", 0)
        reason = getattr(rsp, "reason", "Unknown")
        premise = f"{status:d} ({reason}) from Translate API"
        cause = "Unknown"

        if status == 403:
            cause = "Bad token or upstream API changes"
        elif status == 429:
            cause = "Rate limited by upstream API"
        elif status == 200 and not getattr(translator, "lang_check", True):
            lang = getattr(self.translator, "lang", "unknown")
            cause = f"Unsupported language '{lang}'"
        elif status >= 500:
            cause = "Upstream API error. Try again later."

        return f"{premise}. Probable cause: {cause}"


_NO_TRANSLATION = object()  # this response line holds no translation; keep reading


def _translation_from_line(decoded_line: str, pronounce: bool):
    """The translation in one "MkEWBc" response line, or _NO_TRANSLATION.

    Returns the text (or sentences), or [text, src_pronunciation, tgt_pronunciation]
    when `pronounce` is set. Malformed data raises KeyError/IndexError/TypeError/ValueError.
    """
    outer = list(json.loads(decoded_line))
    parsed_root = list(json.loads(outer[0][2]))
    translations = parsed_root[1][0]
    if len(translations) == 1:
        if len(translations[0]) <= 5:
            literal = translations[0][0]
            return [literal, None, None] if pronounce else literal
        chunks = [
            item[0].strip()
            for item in translations[0][5] or []
            if item and isinstance(item[0], str)
        ]
        translate_text = (" ".join(chunks) + " ") if chunks else ""
        if not pronounce:
            return translate_text
        return [translate_text, *_extract_pronunciation(parsed_root)]
    if len(translations) == 2:
        sentences = [item[0] for item in translations if item]
        if not pronounce:
            return sentences
        return [sentences, *_extract_pronunciation(parsed_root)]
    return _NO_TRANSLATION


class google_translator:
    """Google Translate Web RPC client supporting 108 languages (see LANGUAGES)."""

    def __init__(self, url_suffix="com", timeout=5, proxies=None):
        self.proxies = proxies if isinstance(proxies, dict) else {}
        if url_suffix not in URLS_SUFFIX:
            self.url_suffix = URL_SUFFIX_DEFAULT
        else:
            self.url_suffix = url_suffix
        url_base = f"https://translate.google.{self.url_suffix}"
        self.url = f"{url_base}/_/TranslateWebserverUi/data/batchexecute"
        self.timeout = timeout
        self._local = threading.local()

    def _session(self) -> requests.Session:
        """This thread's HTTP session, kept so repeat calls reuse the open connection.

        Calls run in worker threads (asyncio.to_thread) and requests.Session is not
        thread-safe, so each worker thread gets its own.
        """
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.proxies = dict(self.proxies)
            self._local.session = session
        return session

    def _headers(self) -> dict[str, str]:
        return {
            "Referer": f"https://translate.google.{self.url_suffix}/",
            "User-Agent": _USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        }

    @staticmethod
    def _package_rpc(text, lang_src="auto", lang_tgt="auto") -> str:
        parameter = [[text.strip(), lang_src, lang_tgt, True], [1]]
        escaped_parameter = json.dumps(parameter, separators=(",", ":"))
        rpc = [[[random.choice(_GOOGLE_TTS_RPC), escaped_parameter, None, "generic"]]]
        escaped_rpc = json.dumps(rpc, separators=(",", ":"))
        return f"f.req={quote(escaped_rpc)}&"

    def translate(self, text, lang_tgt="auto", lang_src="auto", pronounce=False):
        """Translate text via Google Translate RPC; returns str or list when pronounce=True or multi-chunk."""
        if text is None:
            return ""
        lang_src = _normalize_lang(lang_src)
        lang_tgt = _normalize_lang(lang_tgt)
        text = str(text)
        if len(text) >= 5000:
            return "Warning: Can only detect less than 5000 characters"
        if len(text) == 0:
            return ""

        form_payload = self._package_rpc(text, lang_src, lang_tgt)
        req = requests.Request(
            method="POST",
            url=self.url,
            data=form_payload,
            headers=self._headers(),
        )
        resp = None
        try:
            session = self._session()
            with session.send(
                request=req.prepare(),
                timeout=self.timeout,
            ) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines(chunk_size=1024):
                    decoded_line = raw_line.decode("utf-8", errors="replace")
                    if "MkEWBc" not in decoded_line:
                        continue
                    result = _translation_from_line(decoded_line, pronounce)
                    if result is not _NO_TRANSLATION:
                        return result
        except requests.exceptions.ConnectTimeout:
            raise
        except requests.exceptions.HTTPError as exc:
            log.debug("%s", exc)
            raise GoogleNewTransError(translator=self, response=resp) from exc
        except requests.exceptions.RequestException as exc:
            log.debug("%s", exc)
            raise GoogleNewTransError(translator=self) from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise GoogleNewTransError("Failed to parse translation response") from exc
        return ""

    def detect(self, text):
        """Detect language code and name as [code, language_name], or '' / None."""
        if text is None:
            return ""
        text = str(text)
        if len(text) >= 5000:
            log.debug("Warning: Can only detect less than 5000 characters")
            return None
        if len(text) == 0:
            return ""

        form_payload = self._package_rpc(text)
        req = requests.Request(
            method="POST",
            url=self.url,
            data=form_payload,
            headers=self._headers(),
        )
        resp = None
        try:
            session = self._session()
            with session.send(
                request=req.prepare(),
                timeout=self.timeout,
            ) as resp:
                resp.raise_for_status()
                for raw_line in resp.iter_lines(chunk_size=1024):
                    decoded_line = raw_line.decode("utf-8", errors="replace")
                    if "MkEWBc" not in decoded_line:
                        continue
                    try:
                        outer = list(json.loads(decoded_line))
                        parsed_root = list(json.loads(outer[0][2]))
                        detect_lang = parsed_root[0][2]
                    except (KeyError, IndexError, TypeError, ValueError) as exc:
                        raise GoogleNewTransError(
                            "Failed to parse language detection response"
                        ) from exc
                    lang_key = str(detect_lang).lower()
                    return [detect_lang, LANGUAGES.get(lang_key, detect_lang)]
        except requests.exceptions.HTTPError as exc:
            log.debug("%s", exc)
            raise GoogleNewTransError(translator=self, response=resp) from exc
        except requests.exceptions.RequestException as exc:
            log.debug("%s", exc)
            raise GoogleNewTransError(translator=self) from exc
        return None
