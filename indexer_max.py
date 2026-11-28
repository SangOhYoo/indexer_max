import asyncio
import aiohttp
import aiomysql
import json
import re
import html
import math
import os
import time
import zlib
import sys
import argparse
import random
import warnings
import subprocess
import unicodedata
import gc
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
import psutil  # [필수] pip install psutil

try:
    import pynvml
    PYNVML_AVAILABLE = True
except ImportError:
    PYNVML_AVAILABLE = False

try:
    from lxml import html as lxml_html
    LXML_HTML_AVAILABLE = True
except ImportError:
    LXML_HTML_AVAILABLE = False

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

# ==============================================================================
# 0. 환경 설정
# ==============================================================================
try:
    if sys.stdout and sys.stdout.encoding != 'utf-8':
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if sys.stderr and sys.stderr.encoding != 'utf-8':
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

CONFIG_FILE = 'config.json'

def load_config():
    if not os.path.exists(CONFIG_FILE):
        print(f"❌ Error: '{CONFIG_FILE}' Not Found.")
        sys.exit(1)
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"❌ Config Load Error: {e}")
        sys.exit(1)

config = load_config()
DB_CONFIG = config['database']
MANTICORE_CONFIG = config['manticore']
MANTICORE_INDEX = 'idx_novel'

SETTINGS = config.get('settings', {})
TABLE_PREFIX = SETTINGS['table_prefix']
OLLAMA_HOSTS = config['ollama']['hosts']
CHUNK_SIZE = SETTINGS['chunk_size']
OVERLAP = SETTINGS['overlap']
INITIAL_BATCH_SIZE = SETTINGS['batch_size']
CONCURRENCY = SETTINGS['concurrency']

FETCH_LIMIT = 5000000

# [설정] 백엔드 타입 (자동 감지 후 config.json에 기록됨)
DETECTED_BACKEND = config.get('backend', None)  # "llamacpp" or "ollama" or None

# [설정] 백엔드별 토큰 안전 마이크로배치 크기
# - llama.cpp (-fa on -c 16384 -b 8192 -ub 8192 -np 2):
#   양방향 어텐션(BGE-M3) 마스크 연산 최소화 및 듀얼 GPU 꼬리 지연(tail latency) 균등화를 위해 8개 / 최대 7,500자
# - ollama: 내부 배치 크기 제한 → 8개 / 최대 7,500자
EMBEDDING_BATCH_LIMIT = 8
EMBEDDING_CHAR_BUDGET = 7500
SLOTS_PER_GPU = 2 if DETECTED_BACKEND == 'llamacpp' else 4

# [설정] 스마트 청크 자동 백업 주기 (기본 500,000 청크; 0이면 비활성화)
# 32GB+ Manticore 데이터를 너무 자주 WSL->Windows 복사하면 수 분씩 인덱싱이 멈추므로 여유 있게 설정
BACKUP_CHUNK_INTERVAL = int(SETTINGS.get('backup_chunk_interval', 500000))

# [설정] 인덱싱 대상 필터 조건
TARGET_CONDITION = ""

# ==============================================================================
# [PERF] 정규식 및 문자 변환 테이블 사전 컴파일
# ==============================================================================
_CTRL_CHARS = list(range(0x00, 0x09)) + [0x0b, 0x0c] + list(range(0x0e, 0x20)) + list(range(0x7f, 0xa0))
_FAST_TRANSLATE = str.maketrans({
    **{c: None for c in _CTRL_CHARS},
    '[': '(',
    ']': ')',
    '、': ',',
})

RE_BR_BLOCKS = re.compile(r'(?:<br\s*/?>|</p>|</div>|</li>|</tr>)', re.IGNORECASE)
RE_SCRIPT_STYLE = re.compile(r'<(script|style)\b[^>]*>.*?</\1>|<!--.*?-->', re.IGNORECASE | re.DOTALL)
RE_PARAGRAPH_BREAK = re.compile(r'\n\s*\n')
RE_JP_NEWLINE = re.compile(r'([ぁ-んァ-ン一-龥])\n')
RE_HTML_TAG = re.compile(r'<[^>]+>')
RE_HTML_ATTR = re.compile(r'[a-zA-Z]+="[^"]*"')
RE_HTML_ENTITY = re.compile(r'&[a-z]+;')
RE_URL = re.compile(r'http[s]?://\S+')
RE_EMAIL = re.compile(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')
RE_JP_BRACKETS = re.compile(r'[「」『』]')
RE_TSUZUKI = re.compile(r'(続き|つづき)[.．…。]*$')
RE_KR_EN1 = re.compile(r'([가-힣])([a-zA-Z0-9])')
RE_KR_EN2 = re.compile(r'([a-zA-Z0-9])([가-힣])')
RE_EN_NUM1 = re.compile(r'([a-zA-Z])(\d)')
RE_EN_NUM2 = re.compile(r'(\d)([a-zA-Z])')
RE_CAMEL1 = re.compile(r'([a-z])([A-Z])')
RE_CAMEL2 = re.compile(r'([A-Z]+)([A-Z][a-z])')
RE_TOCI_NUM = re.compile(r'(^|\s)\d+\.')
RE_COMMA_DUP = re.compile(r'(,\s*)+')
RE_REPEAT_SENT = re.compile(r'([^\s!?.~]{1,60}[!?.~]\s?)\1{2,}')
RE_TILDE = re.compile(r'[~〜]{2,}')
RE_DASH = re.compile(r'[ー−]{2,}')
RE_DOTS = re.compile(r'(・\s*){2,}')
RE_EXCL = re.compile(r'[!！]{2,}')
RE_QUEST = re.compile(r'[?？]{2,}')
RE_PERIOD_JP = re.compile(r'。{2,}')
RE_CHAR_REPEAT = re.compile(r'(\D)\1{5,}')
RE_LONG_STR = re.compile(r'\S{100,}')
RE_ELLIPSIS = re.compile(r'(\.\s*){2,}')
RE_MULTI_SPACE = re.compile(r'\s+')

# 청크 분할용
RE_ANY_SENT_END = re.compile(r'(?:[.?!。！？]["\s」』])|(?:\n)')
RE_NEWLINE = re.compile(r'\n')
RE_COMMA_SPACE = re.compile(r'[,、]\s')

# ==============================================================================
# 1. 오토 튜너 (AutoTuner) & 실제 GPU 연산률 모니터링
# ==============================================================================
class AutoTuner:
    def __init__(self):
        self.current_batch = INITIAL_BATCH_SIZE
        self.min_batch = 8
        self.max_batch = 500

        self.cool_down = 0.0
        self.check_interval = 2.0
        self.last_check = 0.0

        self.TARGET_LOAD = 88.0
        self.CRITICAL_LIMIT = 96.0

        self._nvml_initialized = False
        self._gpu_handles = []
        if PYNVML_AVAILABLE:
            try:
                pynvml.nvmlInit()
                gpu_count = pynvml.nvmlDeviceGetCount()
                self._gpu_handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(gpu_count)]
                self._nvml_initialized = True
            except Exception:
                self._nvml_initialized = False

    def shutdown_nvml(self):
        if self._nvml_initialized:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass
            self._nvml_initialized = False

    async def get_dual_gpu_metrics(self):
        """
        [개선] 정적 VRAM 점유율이 아닌 실제 GPU 연산 사용률(compute %)과 VRAM 위험도를 분리 측정.
        pynvml C API는 ~0.05ms 이내에 반환되므로 스레드풀 스폰 오버헤드 없이 즉시 조회합니다.
        반환: (max_compute_util, max_vram_usage)
        """
        if self._nvml_initialized:
            try:
                max_compute = 0.0
                max_vram = 0.0
                for handle in self._gpu_handles:
                    try:
                        util = pynvml.nvmlDeviceGetUtilizationRates(handle)
                        max_compute = max(max_compute, float(util.gpu))
                    except Exception:
                        pass
                    info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                    if info.total > 0:
                        max_vram = max(max_vram, (info.used / info.total) * 100.0)
                return max_compute, max_vram
            except Exception:
                return 0.0, 0.0

        def _query_gpu():
            try:
                result = subprocess.run(
                    ['nvidia-smi', '--query-gpu=utilization.gpu,memory.used,memory.total', '--format=csv,nounits,noheader'],
                    capture_output=True, text=True, timeout=3
                )
                if result.returncode != 0:
                    return 0.0, 0.0
                max_c, max_m = 0.0, 0.0
                for line in result.stdout.strip().split('\n'):
                    parts = [p.strip() for p in line.split(',')]
                    if len(parts) == 3:
                        c = float(parts[0])
                        used, total = float(parts[1]), float(parts[2])
                        max_c = max(max_c, c)
                        if total > 0:
                            max_m = max(max_m, (used / total) * 100.0)
                return max_c, max_m
            except Exception:
                return 0.0, 0.0

        try:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, _query_gpu)
        except Exception:
            return 0.0, 0.0

    async def tune(self):
        """시스템 메모리/CPU 과부하 시에만 안전하게 감속하고, 정상 범위에서는 휴식 없이 최대 처리량 유지"""
        now = time.time()
        if now - self.last_check < self.check_interval:
            return self.current_batch, self.cool_down

        self.last_check = now
        cpu = psutil.cpu_percent()
        ram = psutil.virtual_memory().percent
        gpu_compute, gpu_vram = await self.get_dual_gpu_metrics()

        # GPU 연산률이 95~100%인 것은 정상 풀가동 상태이므로 감속 사유에서 제외하고,
        # 시스템 메모리(RAM) / VRAM 포화 / CPU 포화만 위험 신호로 취급합니다.
        pressure = max(ram, gpu_vram, cpu * 0.9)

        if pressure > self.CRITICAL_LIMIT:
            old_batch = self.current_batch
            self.current_batch = max(self.min_batch, int(self.current_batch * 0.5))
            self.cool_down = min(3.0, self.cool_down + 0.5)
            print(f"\n   🔥 [CRITICAL] Resource Pressure {pressure:.1f}% (RAM:{ram:.0f}% VRAM:{gpu_vram:.0f}%) -> Step Cut: {old_batch} -> {self.current_batch}")
        elif pressure > self.TARGET_LOAD:
            self.current_batch = max(self.min_batch, int(self.current_batch * 0.85))
            self.cool_down = min(0.5, self.cool_down + 0.05)
        else:
            if gpu_compute < 70.0:
                increase = max(4, int(self.current_batch * 0.25))
                self.current_batch = min(self.max_batch, self.current_batch + increase)
            else:
                self.current_batch = min(self.max_batch, self.current_batch + 2)
            self.cool_down = 0.0

        return self.current_batch, self.cool_down

tuner = AutoTuner()

# ==============================================================================
# 2. 고속 텍스트 정제 및 청크 분할 (멀티코어 워커 호환)
# ==============================================================================
def clean_text(content):
    if not content:
        return ""

    s = str(content)
    if not s.isascii():
        s = unicodedata.normalize('NFKC', s)

    if '&' in s:
        s = html.unescape(s)

    if '<' in s:
        s = RE_BR_BLOCKS.sub(' ', s)
        if '&' in s:
            s = html.unescape(s)
        if '<' in s:
            low = s.lower()
            if '<script' in low or '<style' in low or '<!--' in low:
                if LXML_HTML_AVAILABLE:
                    try:
                        doc = lxml_html.fromstring(s)
                        for bad in doc.xpath('//script|//style'):
                            bad.drop_tree()
                        s = doc.text_content()
                    except Exception:
                        s = RE_SCRIPT_STYLE.sub(' ', s)
                        s = RE_HTML_TAG.sub('  ', s)
                else:
                    try:
                        soup = BeautifulSoup(s, "lxml")
                        s = soup.get_text(separator="  ")
                    except Exception:
                        s = RE_SCRIPT_STYLE.sub(' ', s)
                        s = RE_HTML_TAG.sub('  ', s)
            else:
                s = RE_HTML_TAG.sub('  ', s)

    if '\n' in s or '\r' in s:
        s = s.replace('\r\n', '\n').replace('\r', '\n')
        s = RE_PARAGRAPH_BREAK.sub(' ', s)
        s = RE_JP_NEWLINE.sub(r'\1', s)
        s = s.replace('\n', ' ')

    # 제어문자 삭제 + 괄호/반점 치환 (C 레벨 단일 패스)
    s = s.translate(_FAST_TRANSLATE)

    if '<' in s:
        s = RE_HTML_TAG.sub('', s)
    if '="' in s:
        s = RE_HTML_ATTR.sub('', s)
    if '&' in s:
        s = RE_HTML_ENTITY.sub('', s)
    if 'http' in s:
        s = RE_URL.sub('', s)
    if '@' in s:
        s = RE_EMAIL.sub('', s)

    if '(' in s or ')' in s:
        s = s.replace('(', ' ( ').replace(')', ' ) ')

    s = RE_JP_BRACKETS.sub(' " ', s)
    if '続' in s or 'つづ' in s:
        s = RE_TSUZUKI.sub('', s)

    s = RE_KR_EN1.sub(r'\1 \2', s)
    s = RE_KR_EN2.sub(r'\1 \2', s)
    s = RE_EN_NUM1.sub(r'\1 \2', s)
    s = RE_EN_NUM2.sub(r'\1 \2', s)
    s = RE_CAMEL1.sub(r'\1 \2', s)
    s = RE_CAMEL2.sub(r'\1 \2', s)

    s = RE_TOCI_NUM.sub(' ', s)

    if ',' in s:
        s = RE_COMMA_DUP.sub(', ', s)
    s = RE_REPEAT_SENT.sub(r'\1\1', s)
    if '~' in s or '〜' in s:
        s = RE_TILDE.sub('~', s)
    if 'ー' in s or '−' in s:
        s = RE_DASH.sub('ー', s)
    if '・' in s:
        s = RE_DOTS.sub('...', s)
    if '!' in s or '！' in s:
        s = RE_EXCL.sub('!', s)
    if '?' in s or '？' in s:
        s = RE_QUEST.sub('?', s)
    if '。' in s:
        s = RE_PERIOD_JP.sub('。', s)
    s = RE_CHAR_REPEAT.sub(r'\1\1\1', s)
    s = RE_LONG_STR.sub('', s)

    if '.' in s:
        s = RE_ELLIPSIS.sub(' ... ', s)

    s = RE_MULTI_SPACE.sub(' ', s).strip()
    s = s.strip(' !?.,~ー。";')
    return s

def chunk_text(text, chunk_size=CHUNK_SIZE, overlap=OVERLAP):
    MAX_LENGTH = min(chunk_size, 2000)
    MIN_LENGTH = 300
    LOOKBACK_RANGE = 500
    OVERLAP_SIZE = max(overlap, 200)

    length = len(text)
    chunks = []

    if length <= MAX_LENGTH:
        stripped = text.strip()
        if stripped:
            chunks.append(stripped)
        return chunks

    offset = 0
    while offset < length:
        end_pos = min(offset + MAX_LENGTH, length)

        if end_pos == length:
            chunk = text[offset:end_pos].strip()
            if chunk:
                chunks.append(chunk)
            break

        search_start = max(offset + MIN_LENGTH, end_pos - LOOKBACK_RANGE)
        search_text = text[search_start:end_pos]

        cut_point = -1

        newline_match = None
        for m in RE_NEWLINE.finditer(search_text):
            newline_match = m
        if newline_match is not None:
            cut_point = search_start + newline_match.end()

        if cut_point == -1:
            sent_match = None
            for m in RE_ANY_SENT_END.finditer(search_text):
                sent_match = m
            if sent_match is not None:
                cut_point = search_start + sent_match.end()

        if cut_point == -1:
            comma_match = None
            for m in RE_COMMA_SPACE.finditer(search_text):
                comma_match = m
            if comma_match is not None:
                cut_point = search_start + comma_match.end()

        if cut_point == -1:
            cut_point = end_pos

        real_chunk = text[offset:cut_point].strip()
        if real_chunk:
            chunks.append(real_chunk)

        next_offset = cut_point - OVERLAP_SIZE
        offset = cut_point if next_offset <= offset else next_offset

    return chunks

def generate_manticore_id(bo_table, wr_id, seq):
    board_hash = zlib.crc32(bo_table.encode('utf-8')) & 0x1FF
    m_id = (board_hash << 54) | (wr_id << 20) | (seq & 0xFFFFF)
    return m_id, board_hash

def get_board_hash(bo_table):
    return zlib.crc32(bo_table.encode('utf-8')) & 0x1FF

def parse_timestamp(value):
    if not value:
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, datetime):
        return max(0, int(value.timestamp()))
    if isinstance(value, str):
        val = value.strip()
        if not val or val.startswith('0000-00-00'):
            return 0
        try:
            dt = datetime.strptime(val, "%Y-%m-%d %H:%M:%S")
            return max(0, int(dt.timestamp()))
        except ValueError:
            try:
                dt = datetime.strptime(val[:10], "%Y-%m-%d")
                return max(0, int(dt.timestamp()))
            except ValueError:
                pass
    return 0

def _prepare_rows_worker(items):
    """
    [멀티코어 워커] 게시글 리스트를 병렬로 정제 + 청크 분할합니다.
    items: list of (wr_id, wr_subject, wr_content, wr_name, ca_name, wr_1, wr_last_raw, is_comment_val, chunk_size, overlap)
    반환: list of (wr_id, final_subject, wr_name, final_category, tags, wr_last_ts, is_comment_val, valid_chunks)
    """
    prepared = []
    for (wr_id, wr_subject, wr_content, wr_name, ca_name, wr_1, wr_last_raw, is_comment_val, c_size, c_overlap) in items:
        clean_body = clean_text(wr_content)
        if not clean_body or len(clean_body) < 10:
            clean_body = clean_text(wr_subject)
            if not clean_body or len(clean_body) < 2:
                clean_body = "내용이 없는 게시물"

        raw_chunks = chunk_text(clean_body, chunk_size=c_size, overlap=c_overlap)
        valid_chunks = [ch for ch in raw_chunks if ch and len(ch) >= 5]
        if not valid_chunks and clean_body and len(clean_body.strip()) >= 2:
            valid_chunks = [clean_body.strip()]

        if not valid_chunks:
            continue

        prepared.append((
            wr_id,
            wr_subject or "",
            wr_name or "",
            ca_name or "",
            wr_1 or "",
            parse_timestamp(wr_last_raw),
            is_comment_val,
            valid_chunks,
        ))
    return prepared

def validate_date(date_str, is_end_date=False):
    if not date_str or not date_str.strip():
        return None
    date_str = date_str.strip()
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        if is_end_date:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
    try:
        dt = datetime.strptime(date_str, "%Y%m%d")
        if is_end_date:
            dt = dt.replace(hour=23, minute=59, second=59)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        pass
    raise ValueError(f"지원하지 않는 날짜 형식입니다: '{date_str}'. (지원 형식: YYYY-MM-DD, YYYY-MM-DD HH:MM:SS, YYYYMMDD)")

# ==============================================================================
# 3. Manticore 및 GPU 임베딩 핵심 로직 (Async)
# ==============================================================================
MANTICORE_SCHEMA_BODY = """(
                title       text stored,
                content     text stored,
                author      text stored,
                category    text stored,
                tags        text stored,
                
                bo_table    string,
                wr_id       bigint,
                bn_id       bigint,
                chunk_seq   integer,
                wr_last     timestamp,
                is_comment  integer,
                
                embedding   float_vector knn_type='hnsw' knn_dims='1024' hnsw_similarity='COSINE' hnsw_m='8' hnsw_ef_construction='64' quantization='8bit'
            ) rt_mem_limit='128M' access_blob_attrs='mmap' access_plain_attrs='mmap' min_prefix_len='2' min_infix_len='2' html_strip='1' ngram_len='2' ngram_chars='cjk'"""

async def _create_manticore_pool():
    return await aiomysql.create_pool(
        host=MANTICORE_CONFIG['host'], port=MANTICORE_CONFIG['port'],
        user=MANTICORE_CONFIG['user'], password=MANTICORE_CONFIG['password'],
        db=MANTICORE_CONFIG['db'], autocommit=True,
        pool_recycle=1800, minsize=4, maxsize=12
    )

async def _auto_repair_wsl_manticore_table(cur):
    """
    Windows/WSL 비정상 종료 등으로 idx_novel.ram 이 0바이트로 잘려
    Manticore가 테이블 로드를 거부(directory is not empty / ram-chunks length overflow)할 때 자동 복구합니다.
    """
    wsl_idx_dir = f"/var/lib/manticore/data/{MANTICORE_INDEX}"
    wsl_meta = f"{wsl_idx_dir}/{MANTICORE_INDEX}.meta"
    wsl_ram = f"{wsl_idx_dir}/{MANTICORE_INDEX}.ram"

    check_cmd = f"test -s {wsl_meta} && stat -c '%s' {wsl_ram} 2>/dev/null || echo 'MISSING'"
    probe = subprocess.run(['wsl', '-u', 'root', 'bash', '-c', check_cmd], capture_output=True, text=True, timeout=10)
    ram_stat = probe.stdout.strip()

    # Case 1: .meta 는 정상 존재하고 .ram 만 0바이트(또는 누락)인 경우 → 빈 .ram 헤더 자동 복원
    if ram_stat in ('0', 'MISSING'):
        print(f"🛠️ [Auto-Repair] '{MANTICORE_INDEX}.ram' 손상(0 byte) 감지! 디스크 청크 보존 상태로 자동 복구를 시작합니다...")
        tpl_table = "_idx_ram_tpl"
        await cur.execute(f"DROP TABLE IF EXISTS {tpl_table}")
        await cur.execute(f"CREATE TABLE {tpl_table} {MANTICORE_SCHEMA_BODY}")
        await cur.execute(f"FLUSH RAMCHUNK {tpl_table}")

        repair_script = (
            f"cp /var/lib/manticore/data/{tpl_table}/{tpl_table}.ram /tmp/_valid_empty.ram && "
            f"cp {wsl_meta} /tmp/_meta_backup.meta"
        )
        subprocess.run(['wsl', '-u', 'root', 'bash', '-c', repair_script], check=True, timeout=15)
        await cur.execute(f"DROP TABLE IF EXISTS {tpl_table}")

        restart_script = (
            f"(searchd --stopwait || service manticore stop) && sleep 2 && "
            f"cp /tmp/_meta_backup.meta {wsl_meta} && "
            f"cp /tmp/_valid_empty.ram {wsl_ram} && "
            f"chown manticore:manticore {wsl_ram} {wsl_meta} /var/lib/manticore/data/manticore.json && "
            f"chmod 600 {wsl_ram} {wsl_meta} && "
            f"(service manticore start || searchd) && sleep 3"
        )
        subprocess.run(['wsl', '-u', 'root', 'bash', '-c', restart_script], check=True, timeout=60)
        return "RESTARTED"

    # Case 2: 테이블 파일은 정상이나 manticore.json 에만 미등록된 경우 → 외부 스테이징 경로로 이동 후 IMPORT TABLE
    staging_dir = f"/var/lib/manticore/{MANTICORE_INDEX}_import_staging"
    print(f"🛠️ [Auto-Repair] 스테이징 경로 이동 후 IMPORT TABLE 복구를 시도합니다...")
    subprocess.run(
        ['wsl', '-u', 'root', 'bash', '-c', f"rm -rf {staging_dir} && mv {wsl_idx_dir} {staging_dir}"],
        check=True, timeout=15
    )
    try:
        await cur.execute(f"IMPORT TABLE {MANTICORE_INDEX} FROM '{staging_dir}'")
        subprocess.run(['wsl', '-u', 'root', 'bash', '-c', f"rm -rf {staging_dir}"], capture_output=True, timeout=15)
        return "IMPORTED"
    except Exception:
        # 실패 시 원본 폴더 원상복구
        subprocess.run(
            ['wsl', '-u', 'root', 'bash', '-c', f"if [ -d {staging_dir} ] && [ ! -d {wsl_idx_dir} ]; then mv {staging_dir} {wsl_idx_dir}; fi"],
            capture_output=True, timeout=15
        )
        raise

async def check_and_create_table(pool_manticore):
    print(f"🔍 Checking Manticore table: '{MANTICORE_INDEX}'...")
    need_pool_refresh = False
    async with pool_manticore.acquire() as conn:
        async with conn.cursor() as cur:
            await cur.execute(f"SHOW TABLES LIKE '{MANTICORE_INDEX}'")
            result = await cur.fetchone()
            if result:
                print(f"✅ Table '{MANTICORE_INDEX}' already exists.")
                return pool_manticore

            print(f"⚠️ Table '{MANTICORE_INDEX}' not found. Creating with optimized schema...")
            create_sql = f"CREATE TABLE {MANTICORE_INDEX} {MANTICORE_SCHEMA_BODY}"

            try:
                await cur.execute(create_sql)
                print(f"🎉 Table '{MANTICORE_INDEX}' successfully created!")
                return pool_manticore
            except Exception as e:
                err_msg = str(e)
                if "directory is not empty" in err_msg:
                    print(f"⚠️ Directory exists but table is not loaded. Attempting automatic WSL recovery...")
                    try:
                        mode = await _auto_repair_wsl_manticore_table(cur)
                        if mode == "RESTARTED":
                            need_pool_refresh = True
                        else:
                            print(f"✅ Success! Table '{MANTICORE_INDEX}' recovered via IMPORT.")
                            return pool_manticore
                    except Exception as import_err:
                        print(f"❌ Automatic recovery failed: {import_err}")
                if not need_pool_refresh:
                    print(f"❌ Failed to create or recover table: {e}")
                    raise RuntimeError(f"Manticore table setup failed: {e}")

    if need_pool_refresh:
        pool_manticore.close()
        await pool_manticore.wait_closed()
        pool_manticore = await _create_manticore_pool()
        async with pool_manticore.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(f"SHOW TABLES LIKE '{MANTICORE_INDEX}'")
                if await cur.fetchone():
                    await cur.execute(f"SELECT COUNT(*) FROM {MANTICORE_INDEX}")
                    cnt = (await cur.fetchone())[0]
                    print(f"✅ Success! Table '{MANTICORE_INDEX}' automatically repaired and loaded ({cnt:,} chunks intact)!")
                    return pool_manticore
        raise RuntimeError(f"Manticore table '{MANTICORE_INDEX}' still unavailable after auto-repair.")
    return pool_manticore

class OllamaHealthTracker:
    def __init__(self, hosts):
        self.hosts = hosts
        self.host_alive = {i: True for i in range(len(hosts))}
        self.host_fail_count = {i: 0 for i in range(len(hosts))}
        self.last_health_check = 0.0
        self.health_check_interval = 30.0
        self._round_robin = 0

    def get_alive_hosts(self):
        alive = [i for i, v in self.host_alive.items() if v]
        return alive if alive else list(range(len(self.hosts)))

    def get_next_host(self):
        alive = self.get_alive_hosts()
        idx = alive[self._round_robin % len(alive)]
        self._round_robin += 1
        return idx

    def report_failure(self, host_idx):
        self.host_fail_count[host_idx] += 1
        if self.host_fail_count[host_idx] >= 5:
            if self.host_alive[host_idx]:
                self.host_alive[host_idx] = False
                alive_count = sum(1 for v in self.host_alive.values() if v)
                print(f"\n🔴 [GPU {host_idx} DOWN] LLM Server at {self.hosts[host_idx]} 응답 없음! (남은 GPU: {alive_count}개)")

    def report_success(self, host_idx):
        self.host_fail_count[host_idx] = 0
        if not self.host_alive[host_idx]:
            self.host_alive[host_idx] = True
            print(f"\n🟢 [GPU {host_idx} RECOVERED] LLM Server at {self.hosts[host_idx]} 복구됨!")

    async def check_dead_hosts(self, session):
        now = time.time()
        if now - self.last_health_check < self.health_check_interval:
            return
        self.last_health_check = now

        for idx, alive in self.host_alive.items():
            if alive:
                continue
            for endpoint in ('/health', '/v1/models', '/api/tags'):
                try:
                    async with session.get(f"{self.hosts[idx]}{endpoint}", timeout=aiohttp.ClientTimeout(total=3)) as resp:
                        if resp.status == 200:
                            self.report_success(idx)
                            break
                except Exception:
                    pass

health_tracker = OllamaHealthTracker(OLLAMA_HOSTS)

def is_valid_embedding(emb, expected_dim=1024):
    """[최적화] C 레벨 합산 + math.isfinite로 1024차원 유효성 검증 (~25배 고속화)"""
    if not emb or not isinstance(emb, (list, tuple)) or len(emb) != expected_dim:
        return False
    try:
        return math.isfinite(sum(emb))
    except (TypeError, ValueError):
        return False

def format_vector_sql(emb):
    """[최적화] float32 유효자릿수(6자리)에 맞춰 직렬화 → SQL 페이로드 ~60% 절감 및 파싱 가속"""
    return "(" + ",".join(f"{x:.6g}" for x in emb) + ")"

async def get_embedding(session, text, host_idx, sem, bo_table=""):
    if not text or len(text.strip()) < 2:
        return None
    max_retries = 3
    current_text = text

    async with sem:
        for attempt in range(max_retries):
            actual_host = host_idx if health_tracker.host_alive.get(host_idx, True) else health_tracker.get_next_host()
            url = f"{OLLAMA_HOSTS[actual_host]}/v1/embeddings"

            if attempt > 0:
                wait_time = min(5.0, (1.5 ** attempt)) + random.uniform(0, 0.3)
                await asyncio.sleep(wait_time)

            payload = {"model": "bge-m3", "input": [current_text]}
            try:
                timeout = aiohttp.ClientTimeout(total=60)
                async with session.post(url, json=payload, timeout=timeout) as resp:
                    if resp.status == 200:
                        result = await resp.json()
                        health_tracker.report_success(actual_host)
                        data = result.get('data')
                        if data:
                            emb = data[0].get('embedding')
                            if is_valid_embedding(emb):
                                return emb
                        return None
                    elif resp.status in (400, 413, 500):
                        error_msg = await resp.text()
                        if "NaN" in error_msg or "unsupported value" in error_msg:
                            return None
                        if "too large" in error_msg or "batch size" in error_msg or "context" in error_msg or resp.status in (400, 413):
                            # 입력 길이 초과 에러는 서버 다운이 아니므로 report_failure 호출 안 함
                            current_text = current_text[:max(200, int(len(current_text) * 0.75))]
                            continue
                        health_tracker.report_failure(actual_host)
                    else:
                        health_tracker.report_failure(actual_host)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                health_tracker.report_failure(actual_host)
            except Exception:
                pass
    return None

def _build_token_safe_microbatches(texts):
    """청크 개수 상한과 문자(토큰) 예산을 동시에 지켜 컨텍스트 오버플로우 없는 마이크로배치를 생성합니다."""
    batches = []
    cur_indices = []
    cur_texts = []
    cur_chars = 0
    max_items = EMBEDDING_BATCH_LIMIT
    char_budget = EMBEDDING_CHAR_BUDGET

    for idx, txt in enumerate(texts):
        t_len = len(txt)
        if cur_texts and (len(cur_texts) >= max_items or cur_chars + t_len > char_budget):
            batches.append((cur_indices, cur_texts))
            cur_indices = []
            cur_texts = []
            cur_chars = 0
        cur_indices.append(idx)
        cur_texts.append(txt)
        cur_chars += t_len

    if cur_texts:
        batches.append((cur_indices, cur_texts))
    return batches

async def embed_chunks_dual_gpu(session, texts, sem):
    """
    [V9.0 핵심] 크로스-포스트 토큰 안전 마이크로배칭 + 듀얼 GPU 동적 워커 큐
    - 여러 게시글의 청크를 한데 묶어 HTTP 왕복 횟수를 대폭 절감합니다.
    - 고정 모듈로 배정 대신 공유 큐(Work-Stealing) 방식으로 먼저 끝난 GPU가 즉시 다음 배치를 가져가
      긴 소설과 짧은 글이 섞여 있어도 양쪽 GPU 가동률을 ~100%로 유지합니다.
    """
    if not texts:
        return []

    results = [None] * len(texts)
    microbatches = _build_token_safe_microbatches(texts)
    if not microbatches:
        return results

    queue = asyncio.Queue()
    for mb in microbatches:
        queue.put_nowait(mb)

    failed_items = []
    alive_hosts = health_tracker.get_alive_hosts()

    async def _gpu_worker(assigned_host):
        while True:
            try:
                idxs, batch_texts = queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            host_to_use = assigned_host if health_tracker.host_alive.get(assigned_host, True) else health_tracker.get_next_host()
            url = f"{OLLAMA_HOSTS[host_to_use]}/v1/embeddings"
            succeeded = False

            try:
                timeout = aiohttp.ClientTimeout(total=90)
                async with session.post(url, json={"model": "bge-m3", "input": batch_texts}, timeout=timeout) as resp:
                    if resp.status == 200:
                        payload = await resp.json()
                        health_tracker.report_success(host_to_use)
                        for item in payload.get('data', ()):
                            local_i = item.get('index', 0)
                            if 0 <= local_i < len(idxs):
                                emb = item.get('embedding')
                                if is_valid_embedding(emb):
                                    results[idxs[local_i]] = emb
                        succeeded = True
                    elif resp.status in (400, 413, 500):
                        err_txt = await resp.text()
                        # 토큰/배치 초과 에러는 GPU 장애가 아니므로 다운 카운트에서 제외
                        if not ("too large" in err_txt or "batch size" in err_txt or "context" in err_txt or "NaN" in err_txt):
                            health_tracker.report_failure(host_to_use)
                    else:
                        health_tracker.report_failure(host_to_use)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                health_tracker.report_failure(host_to_use)
            except Exception:
                pass

            if not succeeded:
                for orig_idx, txt in zip(idxs, batch_texts):
                    failed_items.append((orig_idx, txt))
            else:
                # 일부 누락된 인덱스가 있으면 폴백 대상에 추가
                for orig_idx, txt in zip(idxs, batch_texts):
                    if results[orig_idx] is None:
                        failed_items.append((orig_idx, txt))

    workers = []
    slots = max(1, SLOTS_PER_GPU)
    for s in range(slots):
        for h in alive_hosts:
            workers.append(_gpu_worker(h))

    await asyncio.gather(*workers)

    # 실패한 청크만 병렬(asyncio.gather) 단건 폴백 (기존 순차 for-await 병목 제거!)
    if failed_items:
        async def _retry_single(orig_idx, txt):
            emb = await get_embedding(session, txt, health_tracker.get_next_host(), sem)
            if emb is not None:
                results[orig_idx] = emb

        await asyncio.gather(*[_retry_single(i, t) for i, t in failed_items])

    return results

# 하위 호환용 래퍼
async def get_batch_embeddings(session, texts, sem, host_idx=None, batch_sem=None):
    return await embed_chunks_dual_gpu(session, texts, sem)

async def fetch_parents_batch(pool_gnuboard, write_table, parent_ids, cache):
    """[최적화] 댓글 부모 게시글 정보를 N+1 단건 쿼리 대신 단일 IN 쿼리로 일괄 조회"""
    missing = [pid for pid in set(parent_ids) if pid and pid not in cache]
    if not missing:
        return
    if len(cache) > 25000:
        cache.clear()

    async with pool_gnuboard.acquire() as conn:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            for i in range(0, len(missing), 500):
                sub = missing[i:i + 500]
                ids_str = ",".join(map(str, sub))
                await cur.execute(f"SELECT wr_id, wr_subject, ca_name FROM {write_table} WHERE wr_id IN ({ids_str})")
                for r in await cur.fetchall():
                    cache[r['wr_id']] = r
                for pid in sub:
                    cache.setdefault(pid, None)

async def delete_from_manticore(pool_manticore, bo_table, wr_id_list):
    if not wr_id_list:
        return
    batch_size = 500
    b_hash = get_board_hash(bo_table)
    total = len(wr_id_list)
    async with pool_manticore.acquire() as conn:
        async with conn.cursor() as cur:
            for i in range(0, total, batch_size):
                batch = wr_id_list[i:i + batch_size]
                ids_str = ",".join(map(str, batch))
                sql = f"DELETE FROM {MANTICORE_INDEX} WHERE bn_id={b_hash} AND bo_table='{bo_table}' AND wr_id IN ({ids_str})"
                await cur.execute(sql)

async def insert_bulk_manticore(pool_manticore, values_list):
    if not values_list:
        return

    SAFE_CHUNK_LIMIT = 2000
    total_count = len(values_list)

    async with pool_manticore.acquire() as conn:
        async with conn.cursor() as cur:
            for i in range(0, total_count, SAFE_CHUNK_LIMIT):
                current_batch = values_list[i:i + SAFE_CHUNK_LIMIT]
                placeholders = []
                params = []
                for val in current_batch:
                    placeholders.append("(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, " + val[-1] + ")")
                    params.extend(val[:-1])
                sql = f"""INSERT INTO {MANTICORE_INDEX} 
                    (id, title, content, author, category, tags, bo_table, wr_id, bn_id, chunk_seq, wr_last, is_comment, embedding)
                    VALUES {", ".join(placeholders)}"""
                max_db_retries = 3
                for db_attempt in range(max_db_retries):
                    try:
                        await cur.execute(sql, tuple(params))
                        break
                    except Exception as e:
                        if db_attempt < max_db_retries - 1:
                            print(f"\n⚠️ [DB Retry-{db_attempt + 1}] Insert Failed. Retrying...")
                            await asyncio.sleep(1)
                        else:
                            print(f"\n❌ [DB Fail] Final Insert Error: {e}")

async def get_manticore_board_counts(pool_manticore):
    """Manticore 내 게시판별 청크 수를 1회 조회하여 빈 게시판의 불필요한 스캔을 완전히 생략합니다."""
    counts = {}
    try:
        async with pool_manticore.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"SELECT bo_table, COUNT(*) FROM {MANTICORE_INDEX} GROUP BY bo_table LIMIT 1000 OPTION max_matches=1000"
                )
                for bo, cnt in await cur.fetchall():
                    if bo:
                        counts[bo] = int(cnt)
    except Exception:
        pass
    return counts

async def fetch_board_diff_data(pool_gnuboard, pool_manticore, bo_table, mc_board_chunks=None,
                                target_category="", start_date=None, end_date=None):
    """
    [V9.0 고속 메타데이터 대조]
    1) MariaDB와 Manticore 메타데이터를 동시에(asyncio.gather) 조회합니다.
    2) Manticore 조회 시 무거운 전체 청크 GROUP BY 대신 정수형 bn_id + chunk_seq=0 필터를 사용해
       스캔 대상 행 수를 최대 70배 이상 줄이고 5,000,000 고정 버퍼 할당을 제거합니다.
    """
    write_table = f"{TABLE_PREFIX}{bo_table}"

    async def _read_gb():
        gb_map = {}
        async with pool_gnuboard.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(f"SHOW TABLES LIKE '{write_table}'")
                if not await cur.fetchone():
                    return None
                where_clause = TARGET_CONDITION
                params = []
                if target_category:
                    where_clause = (where_clause + " AND ca_name = %s ") if where_clause.strip() else " WHERE ca_name = %s "
                    params.append(target_category)
                if start_date:
                    where_clause = (where_clause + " AND wr_datetime >= %s ") if where_clause.strip() else " WHERE wr_datetime >= %s "
                    params.append(start_date)
                if end_date:
                    where_clause = (where_clause + " AND wr_datetime <= %s ") if where_clause.strip() else " WHERE wr_datetime <= %s "
                    params.append(end_date)

                query = f"SELECT wr_id, wr_last FROM {write_table} {where_clause}"
                if params:
                    await cur.execute(query, tuple(params))
                else:
                    await cur.execute(query)
                for r in await cur.fetchall():
                    gb_map[r[0]] = parse_timestamp(r[1])
        return gb_map

    async def _read_mc():
        mc_map = {}
        if mc_board_chunks is not None and mc_board_chunks.get(bo_table, 0) == 0:
            return mc_map

        b_hash = get_board_hash(bo_table)
        est_limit = FETCH_LIMIT
        if mc_board_chunks is not None and bo_table in mc_board_chunks:
            est_limit = min(FETCH_LIMIT, max(10000, mc_board_chunks[bo_table] + 5000))

        async with pool_manticore.acquire() as conn:
            async with conn.cursor() as cur:
                sql = (
                    f"SELECT wr_id, wr_last FROM {MANTICORE_INDEX} "
                    f"WHERE bn_id={b_hash} AND chunk_seq=0 AND bo_table='{bo_table}' "
                    f"LIMIT {est_limit} OPTION max_matches={est_limit}"
                )
                await cur.execute(sql)
                rows = await cur.fetchall()
                for r in rows:
                    mc_map[r[0]] = parse_timestamp(r[1])

                # 혹시라도 레거시 데이터에 chunk_seq=0이 없는 경우에만 GROUP BY 폴백
                if not mc_map and (mc_board_chunks is None or mc_board_chunks.get(bo_table, 0) > 0):
                    fallback_sql = (
                        f"SELECT wr_id, MAX(wr_last) AS wr_last FROM {MANTICORE_INDEX} "
                        f"WHERE bn_id={b_hash} AND bo_table='{bo_table}' "
                        f"GROUP BY wr_id LIMIT {FETCH_LIMIT} OPTION max_matches={FETCH_LIMIT}"
                    )
                    await cur.execute(fallback_sql)
                    for r in await cur.fetchall():
                        mc_map[r[0]] = parse_timestamp(r[1])
        return mc_map

    gb_map, mc_map = await asyncio.gather(_read_gb(), _read_mc())
    return gb_map, mc_map

async def sync_board(session, pool_gnuboard, pool_manticore, bo_table, process_pool=None,
                     prefetched_diff=None, mc_board_chunks=None,
                     target_category="", force_update=False, start_date=None, end_date=None,
                     enable_auto_backup=True):
    """반환값: (modified_posts_count, inserted_chunks_count, deleted_posts_count)"""
    write_table = f"{TABLE_PREFIX}{bo_table}"
    category_msg = f" (Category: {target_category})" if target_category else ""
    date_msg = f" (Date: {start_date or 'Min'} ~ {end_date or 'Max'})" if (start_date or end_date) else ""
    print(f"\n🔄 [SYNC START] Comparing Table: {write_table}{category_msg}{date_msg}")

    try:
        if prefetched_diff is not None:
            gb_map, mc_map = await prefetched_diff
        else:
            gb_map, mc_map = await fetch_board_diff_data(
                pool_gnuboard, pool_manticore, bo_table,
                mc_board_chunks=mc_board_chunks,
                target_category=target_category,
                start_date=start_date,
                end_date=end_date,
            )
    except Exception as e:
        print(f"❌ Error reading metadata for {bo_table}: {e}")
        return 0, 0, 0

    if gb_map is None:
        print(f"⚠️ Table skipped: {write_table}")
        return 0, 0, 0

    gb_ids = set(gb_map.keys())
    mc_ids = set(mc_map.keys())

    to_delete = []
    if not target_category and not start_date and not end_date:
        to_delete = list(mc_ids - gb_ids)

    if force_update:
        to_upsert = list(gb_ids)
    else:
        to_upsert = [
            wr_id for wr_id, gb_ts in gb_map.items()
            if wr_id not in mc_map or gb_ts != mc_map[wr_id]
        ]

    print(f"📊 {bo_table} -> Delete: {len(to_delete)}, Upsert: {len(to_upsert)}")

    deleted_count = len(to_delete)
    if to_delete:
        print(f"🗑️ Deleting {deleted_count} removed posts...")
        await delete_from_manticore(pool_manticore, bo_table, to_delete)

    if not to_upsert:
        print("✅ No updates needed.")
        del gb_map, mc_map, to_delete, to_upsert
        return 0, 0, deleted_count

    to_upsert.sort()
    total_ops = len(to_upsert)
    sem = asyncio.Semaphore(CONCURRENCY)
    parent_cache = {}
    loop = asyncio.get_running_loop()

    # [적응형 스텝 크기] 게시글당 청크 밀도에 따라 DB 조회 단위를 자동 조절
    # - 장편 소설 게시판(noc 등, 평균 70청크/글): 8~16건씩 끊어 메모리 폭증 방지 + 빠른 진행률 갱신
    # - 단문/댓글 게시판(wm 등, 평균 1청크/글): 최대 400건씩 묶어 DB/GPU 배치 효율 극대화
    TARGET_CHUNKS_PER_STEP = 384
    avg_chunks_per_post = 4.0
    if mc_board_chunks and bo_table in mc_board_chunks and len(mc_ids) > 0:
        avg_chunks_per_post = max(1.0, mc_board_chunks[bo_table] / len(mc_ids))

    FLUSH_CHUNK_INTERVAL = 10000  # 10,000 청크마다 중간 FLUSH (binlog가 기본 전원 보호 수행)
    FLUSH_TIME_INTERVAL = 300.0   # 5분마다 중간 FLUSH
    last_flush_chunks = 0
    last_flush_time = time.time()
    board_start_time = time.time()

    total_chunks_processed = 0
    last_backup_chunk_count = 0

    async def _fetch_and_clean_step(batch_ids):
        """[파이프라인 Stage 1] MariaDB 본문/부모글 일괄 조회 + 멀티코어 CPU 전처리/청킹"""
        if not batch_ids:
            return batch_ids, []
        ids_str = ",".join(map(str, batch_ids))
        rows = []
        try:
            async with pool_gnuboard.acquire() as conn:
                async with conn.cursor(aiomysql.DictCursor) as cur:
                    sql = f"""SELECT wr_id, wr_parent, wr_is_comment, wr_subject, wr_content, wr_name, ca_name, wr_1, wr_last 
                        FROM {write_table} WHERE wr_id IN ({ids_str})"""
                    await cur.execute(sql)
                    rows = await cur.fetchall()
        except UnicodeDecodeError:
            print(f"\n⚠️ [Encoding Error] Batch fetch failed. Retrying item-by-item to isolate corrupt data...")
            rows = []
            for single_id in batch_ids:
                try:
                    async with pool_gnuboard.acquire() as conn:
                        async with conn.cursor(aiomysql.DictCursor) as cur:
                            s_sql = f"""SELECT wr_id, wr_parent, wr_is_comment, wr_subject, wr_content, wr_name, ca_name, wr_1, wr_last 
                                FROM {write_table} WHERE wr_id = {single_id}"""
                            await cur.execute(s_sql)
                            one_row = await cur.fetchone()
                            if one_row:
                                rows.append(one_row)
                except UnicodeDecodeError:
                    print(f"   ❌ Skipping Corrupt Post ID: {single_id} (Data damaged)")
                except Exception as e:
                    print(f"   ❌ Error on ID {single_id}: {e}")

        if not rows:
            return batch_ids, []

        # 댓글 부모 제목/카테고리 단일 IN 쿼리 일괄 조회
        comment_parent_ids = [r['wr_parent'] for r in rows if r['wr_is_comment'] == 1]
        if comment_parent_ids:
            try:
                await fetch_parents_batch(pool_gnuboard, write_table, comment_parent_ids, parent_cache)
            except Exception:
                pass

        worker_input = []
        for r in rows:
            subj = r['wr_subject'] or ""
            cat = r['ca_name'] or ""
            is_cmt = 1 if r['wr_is_comment'] == 1 else 0
            if is_cmt:
                p_info = parent_cache.get(r['wr_parent'])
                if p_info:
                    subj = f"↳ [Comment] {p_info['wr_subject']}"
                    cat = f"{p_info['ca_name']} (Comment)" if cat else "Comment"
                else:
                    subj = "[Comment] (Deleted)"
            worker_input.append((
                r['wr_id'], subj, r['wr_content'], r['wr_name'], cat, r['wr_1'],
                r['wr_last'], is_cmt, CHUNK_SIZE, OVERLAP
            ))

        if process_pool is not None and len(worker_input) >= 4:
            # 멀티코어 병렬 분할 처리
            split_n = min(len(worker_input), 8)
            step_sz = (len(worker_input) + split_n - 1) // split_n
            slices = [worker_input[i:i + step_sz] for i in range(0, len(worker_input), step_sz)]
            chunked_lists = await asyncio.gather(
                *[loop.run_in_executor(process_pool, _prepare_rows_worker, sl) for sl in slices]
            )
            prepared = [item for sub in chunked_lists for item in sub]
        else:
            prepared = await loop.run_in_executor(None, _prepare_rows_worker, worker_input)

        return batch_ids, prepared

    def _compute_step_size(tuner_cap):
        adaptive = int(TARGET_CHUNKS_PER_STEP / max(1.0, avg_chunks_per_post))
        return max(8, min(tuner_cap, adaptive, 400))

    # 첫 번째 스텝 프리페치 시작
    dynamic_cap, _ = await tuner.tune()
    first_end = min(_compute_step_size(dynamic_cap), total_ops)
    prefetch_task = asyncio.create_task(_fetch_and_clean_step(to_upsert[0:first_end]))
    current_idx = 0
    next_fetch_start = first_end

    while current_idx < total_ops:
        dynamic_cap, cool_down = await tuner.tune()
        if cool_down > 0:
            await asyncio.sleep(cool_down)

        await health_tracker.check_dead_hosts(session)

        # 현재 스텝의 DB 조회 + CPU 전처리 결과 수령
        batch_ids, prepared_posts = await prefetch_task
        step_len = len(batch_ids)

        # GPU가 현재 스텝을 임베딩하는 동안 다음 스텝을 백그라운드에서 미리 DB 조회 + CPU 전처리!
        if next_fetch_start < total_ops:
            next_step_sz = _compute_step_size(dynamic_cap)
            next_end = min(next_fetch_start + next_step_sz, total_ops)
            prefetch_task = asyncio.create_task(_fetch_and_clean_step(to_upsert[next_fetch_start:next_end]))
            next_fetch_start = next_end

        # 모든 게시글의 청크를 평탄화하여 듀얼 GPU 큐로 일괄 발사
        flat_chunks = []
        post_ranges = []  # (post_tuple, start_pos, count)
        for post_item in prepared_posts:
            v_chunks = post_item[7]
            start_p = len(flat_chunks)
            flat_chunks.extend(v_chunks)
            post_ranges.append((post_item, start_p, len(v_chunks)))

        if flat_chunks and step_len > 0:
            observed_ratio = len(flat_chunks) / step_len
            avg_chunks_per_post = 0.7 * avg_chunks_per_post + 0.3 * observed_ratio

        bulk_values = []
        succeeded_update_ids = []

        if flat_chunks:
            flat_embeddings = await embed_chunks_dual_gpu(session, flat_chunks, sem)
            board_hash = get_board_hash(bo_table)

            for (post_item, start_p, count) in post_ranges:
                wr_id, final_subject, wr_name, final_category, tags, wr_last_ts, is_comment_val, v_chunks = post_item
                stored_seq = 0
                for local_i in range(count):
                    emb = flat_embeddings[start_p + local_i]
                    if emb is None:
                        continue
                    # [중요] 저장되는 청크 순번을 0부터 연속 부여하여 chunk_seq=0 메타데이터 불변성 100% 보장
                    m_id = (board_hash << 54) | (wr_id << 20) | (stored_seq & 0xFFFFF)
                    vec_str = format_vector_sql(emb)
                    bulk_values.append((
                        m_id, final_subject, v_chunks[local_i], wr_name, final_category,
                        tags, bo_table, wr_id, board_hash,
                        stored_seq, wr_last_ts, is_comment_val, vec_str
                    ))
                    stored_seq += 1

                if stored_seq > 0 and wr_id in mc_ids:
                    succeeded_update_ids.append(wr_id)

        # [전원/중단 안전성 강화] 임베딩이 완료된 직후에만 기존 청크를 삭제하고 즉시 삽입 (공백 시간 수 ms)
        if succeeded_update_ids:
            await delete_from_manticore(pool_manticore, bo_table, succeeded_update_ids)

        if bulk_values:
            await insert_bulk_manticore(pool_manticore, bulk_values)
            total_chunks_processed += len(bulk_values)

        current_idx += step_len
        now = time.time()

        # [자동 백업] 대용량 작업 시 설정된 청크 간격마다 백업 수행
        if enable_auto_backup and BACKUP_CHUNK_INTERVAL > 0 and (total_chunks_processed - last_backup_chunk_count >= BACKUP_CHUNK_INTERVAL):
            print(f"\n📦 [Auto Backup] {total_chunks_processed:,}개 청크 누적 처리됨. 자동 백업을 시작합니다...")
            try:
                proc = await asyncio.create_subprocess_exec(sys.executable, 'backup_manticore.py')
                await proc.wait()
                if proc.returncode == 0:
                    print(f"✅ 자동 백업 성공. 인덱싱 작업을 재개합니다.")
                else:
                    print(f"⚠️ 자동 백업 실패 (에러 코드: {proc.returncode})")
            except Exception as e:
                print(f"❌ 자동 백업 실행 중 예외 발생: {e}")

            last_backup_chunk_count = total_chunks_processed
            now = time.time()
            last_flush_time = now
            last_flush_chunks = total_chunks_processed

        # [전원 보호] 과도한 디스크 청크 파편화를 막기 위해 합리적 주기로만 RAMCHUNK FLUSH
        need_flush = (
            (total_chunks_processed - last_flush_chunks >= FLUSH_CHUNK_INTERVAL)
            or (now - last_flush_time >= FLUSH_TIME_INTERVAL and total_chunks_processed > last_flush_chunks)
        )
        if need_flush:
            try:
                async with pool_manticore.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(f"FLUSH RAMCHUNK {MANTICORE_INDEX}")
                last_flush_chunks = total_chunks_processed
                last_flush_time = now
                print(f"\n💾 [Auto Save] RAMCHUNK Flushed at {current_idx:,} posts ({total_chunks_processed:,} chunks).")
            except Exception:
                pass

        elapsed = now - board_start_time
        post_speed = current_idx / elapsed if elapsed > 0 else 0
        chunk_speed = total_chunks_processed / elapsed if elapsed > 0 else 0
        eta_sec = (total_ops - current_idx) / post_speed if post_speed > 0 else 0
        eta_str = format_elapsed_time(eta_sec)

        alive_gpus = sum(1 for v in health_tracker.host_alive.values() if v)
        print(
            f"\r🚀 {bo_table}: {current_idx:,}/{total_ops:,} "
            f"(Step:{step_len} | {post_speed:.1f}글/s, {chunk_speed:.1f}청크/s | ETA:{eta_str} | GPU:{alive_gpus})   ",
            end="", flush=True
        )

    print(f"\n✨ {bo_table} Sync Completed ({total_ops:,} posts, {total_chunks_processed:,} chunks).")

    del gb_map, mc_map, to_delete, to_upsert, parent_cache
    gc.collect()
    return total_ops, total_chunks_processed, deleted_count

# ==============================================================================
# 4. 조건부 Manticore 인덱스 최적화 (불필요한 32GB+ HNSW 재압축 방지)
# ==============================================================================
async def smart_optimize_manticore(pool_manticore, force_optimize=False, skip_optimize=False):
    if skip_optimize:
        print("\n⏭️  [Optimize] --no-optimize 옵션으로 인덱스 최적화를 건너뜁니다.")
        return

    try:
        async with pool_manticore.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(f"SHOW TABLE {MANTICORE_INDEX} STATUS")
                status_map = {k: v for k, v in await cur.fetchall()}

                indexed_docs = int(status_map.get('indexed_documents', 0) or 0)
                killed_docs = int(status_map.get('killed_documents', 0) or 0)
                disk_chunks = int(status_map.get('disk_chunks', 0) or 0)
                killed_ratio = (killed_docs / indexed_docs) if indexed_docs > 0 else 0.0

                need_deep_clean = (
                    force_optimize
                    or killed_docs >= 50000
                    or killed_ratio >= 0.05
                )
                should_optimize = need_deep_clean or (disk_chunks > 12)

                if not should_optimize:
                    print(
                        f"\n✅ [Optimize 생략] 인덱스 상태 양호 "
                        f"(디스크 청크: {disk_chunks}개, 삭제 문서: {killed_docs:,}/{indexed_docs:,} [{killed_ratio * 100:.2f}%]) "
                        f"→ 불필요한 대용량 HNSW 병합 생략 (--optimize 로 강제 실행 가능)"
                    )
                    return

                # 삭제 문서 대청소(>=5만건, >=5%, 또는 --optimize) 시에는 cutoff=1로 전체 병합하여 삭제 문서를 0건으로 물리 제거,
                # 단순 청크 파편화(>12개) 시에는 cutoff=6으로 작은 청크들만 병합
                target_cutoff = 1 if need_deep_clean else 6
                mode_label = "전체 대청소" if target_cutoff == 1 else "청크 병합"
                print(
                    f"\n🚀 [Optimize - {mode_label}] 조건 충족 "
                    f"(청크: {disk_chunks}개, 삭제 문서: {killed_docs:,}건 [{killed_ratio * 100:.1f}%]). "
                    f"OPTIMIZE TABLE 실행 중 (cutoff={target_cutoff})..."
                )
                await cur.execute(f"OPTIMIZE TABLE {MANTICORE_INDEX} OPTION cutoff={target_cutoff}")
                print("✅ [Optimize] Manticore 백그라운드 인덱스 최적화 요청 완료.")
    except Exception as opt_err:
        print(f"⚠️ [Optimize Warning] 인덱스 상태 확인/최적화 실패: {opt_err}")

# ==============================================================================
# 5. 메인 실행 및 자가점검 (서버 기동 자동 대기 포함)
# ==============================================================================
def _apply_backend_limits(backend_type):
    global DETECTED_BACKEND, EMBEDDING_BATCH_LIMIT, EMBEDDING_CHAR_BUDGET, SLOTS_PER_GPU
    DETECTED_BACKEND = backend_type
    if backend_type == 'llamacpp':
        EMBEDDING_BATCH_LIMIT = 8
        EMBEDDING_CHAR_BUDGET = 7500
        SLOTS_PER_GPU = 2
    else:
        EMBEDDING_BATCH_LIMIT = 8
        EMBEDDING_CHAR_BUDGET = 7500
        SLOTS_PER_GPU = 4

def _update_backend_config(backend_type):
    _apply_backend_limits(backend_type)
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
        if cfg.get('backend') != backend_type:
            cfg['backend'] = backend_type
            with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, indent=4, ensure_ascii=False)
            print(f"   ✅ config.json 업데이트 완료: backend = \"{backend_type}\"")
    except Exception as e:
        print(f"   ⚠️ config.json 업데이트 실패: {e}")

async def _probe_single_llm_host(session, host, wait_seconds=20.0):
    """LLM 서버가 막 시작된 경우 모델 로딩이 끝날 때까지 최대 wait_seconds 동안 폴링합니다."""
    deadline = time.time() + wait_seconds
    while True:
        # 1) llama.cpp 체크 (/health + /v1/models)
        try:
            async with session.get(f"{host}/v1/models", timeout=aiohttp.ClientTimeout(total=2)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if 'data' in data:
                        models = [m.get('id', '') for m in data.get('data', [])]
                        model_found = any('bge-m3' in str(m).lower() for m in models) or len(models) > 0
                        return True, model_found, 'llamacpp'
        except Exception:
            pass

        # 2) Ollama 체크 (/api/tags)
        try:
            async with session.get(f"{host}/api/tags", timeout=aiohttp.ClientTimeout(total=2)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    if 'models' in data:
                        models = [m.get('name', '') for m in data.get('models', [])]
                        model_found = any('bge-m3' in str(m).lower() for m in models)
                        return True, model_found, 'ollama'
        except Exception:
            pass

        if time.time() >= deadline:
            return False, False, None
        await asyncio.sleep(0.4)

async def run_self_check():
    print("\n========================================================")
    print("🔍 [System Self-Check] 서비스 가동 상태 병렬 점검")
    print("========================================================")

    async def _check_mariadb():
        try:
            conn = await aiomysql.connect(
                host=DB_CONFIG['host'],
                port=DB_CONFIG.get('port', 3306),
                user=DB_CONFIG['user'],
                password=DB_CONFIG['password'],
                db=DB_CONFIG['db'],
                connect_timeout=3
            )
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1")
            await conn.ensure_closed()
            return True, None
        except Exception as e:
            return False, e

    async def _check_manticore():
        try:
            conn = await aiomysql.connect(
                host=MANTICORE_CONFIG['host'],
                port=int(MANTICORE_CONFIG['port']),
                user=MANTICORE_CONFIG['user'],
                password=MANTICORE_CONFIG['password'],
                db=MANTICORE_CONFIG.get('db', ''),
                connect_timeout=3
            )
            async with conn.cursor() as cur:
                await cur.execute("SELECT 1")
            await conn.ensure_closed()
            return True, None
        except Exception as e:
            return False, e

    async with aiohttp.ClientSession() as session:
        (mariadb_ok, mariadb_err), (manticore_ok, manticore_err), *llm_results = await asyncio.gather(
            _check_mariadb(),
            _check_manticore(),
            *[_probe_single_llm_host(session, h, wait_seconds=20.0) for h in OLLAMA_HOSTS]
        )

    if mariadb_ok:
        print(f"  [+] MariaDB ({DB_CONFIG['host']}): 🟢 연결 성공 (OK)")
    else:
        print(f"  [+] MariaDB ({DB_CONFIG['host']}): 🔴 연결 실패 ({mariadb_err})")

    if manticore_ok:
        print(f"  [+] Manticore Search ({MANTICORE_CONFIG['host']}:{MANTICORE_CONFIG['port']}): 🟢 연결 성공 (OK)")
    else:
        print(f"  [+] Manticore Search ({MANTICORE_CONFIG['host']}:{MANTICORE_CONFIG['port']}): 🔴 연결 실패 ({manticore_err})")

    active_ollama_hosts = 0
    detected_backend_now = None
    for idx, (host, (host_is_up, model_found, b_type)) in enumerate(zip(OLLAMA_HOSTS, llm_results)):
        if host_is_up:
            if b_type and not detected_backend_now:
                detected_backend_now = b_type
            model_status = "🟢 'bge-m3' 준비됨" if model_found else "⚠️ 'bge-m3' 모델 미확인"
            print(f"  [+] LLM Server {idx + 1} ({host}, {b_type}): 🟢 가동 중 | {model_status}")
            if model_found:
                active_ollama_hosts += 1
            health_tracker.host_alive[idx] = True
        else:
            print(f"  [+] LLM Server {idx + 1} ({host}): 🔴 연결 실패 또는 서버 응답 없음")
            health_tracker.host_alive[idx] = False

    if detected_backend_now:
        _update_backend_config(detected_backend_now)
    elif DETECTED_BACKEND:
        _apply_backend_limits(DETECTED_BACKEND)

    ollama_ok = active_ollama_hosts > 0
    print("========================================================")

    if not mariadb_ok or not manticore_ok or not ollama_ok:
        print("❌ [경고] 일부 필수 서비스가 준비되지 않았습니다.")
        if not mariadb_ok:
            print("  - MariaDB 연결 실패 (DB 서버 작동 상태 확인 필요)")
        if not manticore_ok:
            print("  - Manticore Search 연결 실패 (Manticore 서비스 작동 상태 확인 필요)")
        if not ollama_ok:
            if len(OLLAMA_HOSTS) == 0:
                print("  - 설정 파일에 LLM 호스트 정보가 없습니다.")
            elif active_ollama_hosts < len(OLLAMA_HOSTS):
                print(f"  - 일부 LLM 호스트가 비활성 상태이거나 모델이 없습니다. ({active_ollama_hosts}/{len(OLLAMA_HOSTS)} 정상)")
        print("========================================================")

        try:
            print("계속 진행하시겠습니까? (y/n, 기본값: y): ", end="", flush=True)
            loop = asyncio.get_running_loop()
            answer = await loop.run_in_executor(None, input)
            if answer.strip().lower() in ['n', 'no']:
                print("❌ 사용자가 실행을 중단했습니다.")
                sys.exit(1)
        except (EOFError, OSError):
            print("⚠️ 비대화형 환경이거나 입력을 받을 수 없어 자동으로 계속 진행합니다.")
    else:
        print(f"🟢 모든 필수 서비스 정상 작동 중 (Backend: {DETECTED_BACKEND}, MicroBatch: {EMBEDDING_BATCH_LIMIT}, Slots/GPU: {SLOTS_PER_GPU})")
        print("========================================================\n")

def format_elapsed_time(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}시간 {m}분 {s}초"
    elif m > 0:
        return f"{m}분 {s}초"
    else:
        return f"{s}초"

async def main():
    main_start_time = time.time()
    print("=== Python Indexer V9.0 (Multi-Core Pipeline + Dual-GPU Work Queue) ===")

    parser = argparse.ArgumentParser(description="Python Indexer V9.0")
    parser.add_argument('-b', '--board', type=str, default='', help='작업할 게시판명 (bo_table)')
    parser.add_argument('-c', '--category', type=str, default='', help='작업할 카테고리명 (ca_name)')
    parser.add_argument('-f', '--force', action='store_true', help='기존 데이터를 무시하고 강제 재색인')
    parser.add_argument('-s', '--start-date', type=str, default=None, help='시작일 (YYYY-MM-DD, YYYY-MM-DD HH:MM:SS, YYYYMMDD)')
    parser.add_argument('-e', '--end-date', type=str, default=None, help='종료일 (YYYY-MM-DD, YYYY-MM-DD HH:MM:SS, YYYYMMDD)')
    parser.add_argument('--optimize', action='store_true', help='종료 시 Manticore OPTIMIZE TABLE 강제 실행')
    parser.add_argument('--no-optimize', action='store_true', help='종료 시 Manticore OPTIMIZE TABLE 건너뛰기')
    parser.add_argument('--no-backup', action='store_true', help='인덱싱 도중 주기적 자동 백업 비활성화')
    parser.add_argument('--workers', type=int, default=min(8, max(2, (os.cpu_count() or 4) // 2)),
                        help='텍스트 정제/청킹용 멀티코어 프로세스 수')

    args = parser.parse_args()

    target_board_input = args.board.strip()
    target_category_input = args.category.strip()
    force_update = args.force

    start_date_input = None
    if args.start_date:
        try:
            start_date_input = validate_date(args.start_date, is_end_date=False)
        except ValueError as e:
            parser.error(str(e))

    end_date_input = None
    if args.end_date:
        try:
            end_date_input = validate_date(args.end_date, is_end_date=True)
        except ValueError as e:
            parser.error(str(e))

    # 자가점검 및 백엔드 자동 설정
    await run_self_check()

    if target_board_input:
        print(f"\n[ 수동 작업 모드 ]")
        print(f" 👉 게시판: {target_board_input}")
        if target_category_input:
            print(f" 👉 카테고리: {target_category_input}")
        if start_date_input:
            print(f" 👉 시작일: {start_date_input}")
        if end_date_input:
            print(f" 👉 종료일: {end_date_input}")
        if force_update:
            print(f" 👉 강제 업데이트(Force) 활성화됨")
        print("=" * 40 + "\n")

    pool_gnuboard = await aiomysql.create_pool(
        **DB_CONFIG, autocommit=True, pool_recycle=1800,
        minsize=5, maxsize=20
    )
    pool_manticore = await _create_manticore_pool()
    print(f"✅ DB Connected. (CPU Workers: {args.workers})")

    process_pool = ProcessPoolExecutor(max_workers=args.workers) if args.workers > 1 else None
    total_modified_posts = 0
    total_inserted_chunks = 0
    total_deleted_posts = 0
    unflushed_changes = False
    diff_tasks = []

    try:
        pool_manticore = await check_and_create_table(pool_manticore)

        connector = aiohttp.TCPConnector(
            limit=64,
            limit_per_host=32,
            keepalive_timeout=300,
            enable_cleanup_closed=True
        )
        async with aiohttp.ClientSession(connector=connector) as session:
            target_boards = []
            if target_board_input:
                target_boards.append(target_board_input)
            else:
                async with pool_gnuboard.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(f"SHOW TABLES LIKE '{TABLE_PREFIX}%'")
                        result = await cur.fetchall()
                        for r in result:
                            bo_id = r[0][len(TABLE_PREFIX):]
                            if bo_id:
                                target_boards.append(bo_id)

                PRIORITY_LIST = ['noc', 'jp', 'wm', 'trs', 'private', 'wolf', 'sora', 'yajun']
                target_boards.sort(key=lambda x: PRIORITY_LIST.index(x) if x in PRIORITY_LIST else 999)

            print(f"📋 Found {len(target_boards)} boards.")

            # Manticore 게시판별 청크 현황 1회 사전 조회 (빈 게시판 스캔 제거 + 적응형 스텝 크기 산출)
            mc_board_chunks = await get_manticore_board_counts(pool_manticore) if len(target_boards) > 1 else None

            global_board_total = len(target_boards)

            # [고속 병렬 프리페치] 최대 6개 게시판의 메타데이터 대조를 백그라운드에서 동시 수행하여
            # 변경사항이 없는 다수의 게시판을 대기 시간 없이 즉시 통과합니다.
            meta_sem = asyncio.Semaphore(6)

            async def _bounded_diff(bo_name):
                async with meta_sem:
                    return await fetch_board_diff_data(
                        pool_gnuboard, pool_manticore, bo_name,
                        mc_board_chunks=mc_board_chunks,
                        target_category=target_category_input,
                        start_date=start_date_input,
                        end_date=end_date_input,
                    )

            diff_tasks = [asyncio.create_task(_bounded_diff(bo)) for bo in target_boards]

            for idx_b, bo_table in enumerate(target_boards):
                global_board_idx = idx_b + 1
                current_diff_task = diff_tasks[idx_b]

                if global_board_total > 1:
                    global_elapsed = time.time() - main_start_time
                    print(f"\n📊 [Global Progress] 게시판 {global_board_idx}/{global_board_total} ({bo_table}) | 누적 경과: {format_elapsed_time(global_elapsed)}")

                mod_posts, ins_chunks, del_posts = await sync_board(
                    session, pool_gnuboard, pool_manticore, bo_table,
                    process_pool=process_pool,
                    prefetched_diff=current_diff_task,
                    mc_board_chunks=mc_board_chunks,
                    target_category=target_category_input,
                    force_update=force_update,
                    start_date=start_date_input,
                    end_date=end_date_input,
                    enable_auto_backup=(not args.no_backup),
                )

                total_modified_posts += mod_posts
                total_inserted_chunks += ins_chunks
                total_deleted_posts += del_posts

                # [핵심 개선] 변경사항이 없는 게시판에서는 불필요한 FLUSH RAMCHUNK 완전 생략!
                if ins_chunks > 0 or del_posts > 0:
                    unflushed_changes = True
                    # 대량 청크(>= 2,000)가 변경된 게시판 직후에만 디스크 반영, 소량 변경은 종료 시 1회 일괄 FLUSH
                    if ins_chunks >= 2000:
                        try:
                            print("🧹 Flushing RAMCHUNK to Disk...")
                            async with pool_manticore.acquire() as conn:
                                async with conn.cursor() as cur:
                                    await cur.execute(f"FLUSH RAMCHUNK {MANTICORE_INDEX}")
                            unflushed_changes = False
                        except Exception:
                            pass

            # 미반영 변경사항이 있을 때만 최종 1회 FLUSH RAMCHUNK 실행
            if unflushed_changes:
                try:
                    print("\n🧹 Final Flushing RAMCHUNK to Disk...")
                    async with pool_manticore.acquire() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(f"FLUSH RAMCHUNK {MANTICORE_INDEX}")
                except Exception:
                    pass

            # 조건부 스마트 OPTIMIZE TABLE (파편화/삭제 비율이 높거나 --optimize 시에만 수행)
            await smart_optimize_manticore(
                pool_manticore,
                force_optimize=args.optimize,
                skip_optimize=args.no_optimize,
            )

    except Exception:
        import traceback
        print(f"\n❌ Critical Error: An unexpected error occurred. Details below:")
        traceback.print_exc()
    finally:
        for t in diff_tasks:
            if not t.done():
                t.cancel()
        if diff_tasks:
            await asyncio.gather(*diff_tasks, return_exceptions=True)

        if process_pool is not None:
            process_pool.shutdown(wait=False, cancel_futures=True)

        print("\n🔌 Closing DB connections...")
        pool_gnuboard.close()
        await pool_gnuboard.wait_closed()
        pool_manticore.close()
        await pool_manticore.wait_closed()

        tuner.shutdown_nvml()

        total_elapsed = time.time() - main_start_time
        print("\n" + "=" * 60)
        print(f"📈 처리 요약: 업데이트 {total_modified_posts:,}건 ({total_inserted_chunks:,}청크) | 삭제 {total_deleted_posts:,}건")
        print(f"⏱️  전체 인덱싱 소요시간: {format_elapsed_time(total_elapsed)} (총 {total_elapsed:.1f}초)")
        print("=" * 60)
        print("👋 Finished.")

if __name__ == "__main__":
    if os.name == 'nt':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    asyncio.run(main())
