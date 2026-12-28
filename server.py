from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
import json
import time
import threading
import queue
import hashlib
import signal
import logging
from collections import defaultdict
import random
import uuid
import socket
import os
import traceback
import subprocess
import shutil
import multiprocessing
import re
from urllib.parse import urlparse, parse_qs, parse_qsl
import decimal
import math
import redis
import base64
from dataclasses import dataclass, field
from datetime import datetime
from dotenv import load_dotenv
from pydub import AudioSegment
import io
import urllib.request
import urllib.error

# Load environment variables at the very beginning
load_dotenv(".env", override=True)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Get hostname for pod identification
HOSTNAME = socket.gethostname()

# Initialize Redis connection if available
redis_client = None
try:
    redis_url = os.environ.get('REDIS_URL')
    if redis_url:
        redis_client = redis.from_url(redis_url, decode_responses=True)
        redis_client.ping()  # Test connection
        logger.info("✅ Connected to Redis via REDIS_URL")
    else:
        # Try individual parameters
        redis_host = os.environ.get('REDIS_HOST')
        redis_port = int(os.environ.get('REDIS_PORT', 6379))
        redis_pass = os.environ.get('REDIS_PASS')
        
        if redis_host:
            redis_client = redis.Redis(
                host=redis_host,
                port=redis_port,
                password=redis_pass,
                decode_responses=True
            )
            redis_client.ping()  # Test connection
            logger.info(f"✅ Connected to Redis at {redis_host}:{redis_port}")
        else:
            logger.warning("⚠️ Redis not configured - audio processing endpoints will not work")
except Exception as e:
    logger.error(f"❌ Failed to connect to Redis: {e}")
    redis_client = None

# Add function to detect if running in Linkerd mesh
def is_in_linkerd_mesh():
    """Detect if this server is running in Linkerd mesh"""
    # Check for Linkerd proxy environment variables
    linkerd_env_vars = [
        'LINKERD_PROXY_IDENTITY_DIR',
        'LINKERD_PROXY_CONTROL_URL',
        'LINKERD_PROXY_ADMIN_LISTEN_ADDR',
        '_LINKERD_PROXY_ID'
    ]
    for var in linkerd_env_vars:
        if var in os.environ:
            return True
    
    # Check if linkerd-proxy process is running
    try:
        result = subprocess.run(
            ['ps', 'aux'], 
            capture_output=True, 
            text=True, 
            timeout=1
        )
        if 'linkerd-proxy' in result.stdout:
            return True
    except Exception:
        pass
    
    # Check if Linkerd proxy port is accessible (default 4191 for admin API)
    try:
        import socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        result = sock.connect_ex(('127.0.0.1', 4191))
        sock.close()
        if result == 0:  # Port is open
            return True
    except Exception:
        pass
        
    return False

# Initialize mesh detection
RUNNING_IN_MESH = is_in_linkerd_mesh()
if RUNNING_IN_MESH:
    logger.info("🔗 Server detected it's running in a Linkerd mesh")
else:
    logger.info("🔗 Server is NOT running in a Linkerd mesh")

def _burn_float(duration_seconds):
    end_time = time.time() + duration_seconds
    accumulator = 0.0001
    # Tight floating-point loop to keep a CPU core busy
    while time.time() < end_time:
        accumulator = math.sqrt(accumulator * accumulator + 1.2345)

def _is_prime(n):
    if n <= 1:
        return False
    if n <= 3:
        return True
    if n % 2 == 0 or n % 3 == 0:
        return False
    i = 5
    # Check divisibility by numbers of the form 6k ± 1
    while i * i <= n:
        if n % i == 0 or n % (i + 2) == 0:
            return False
        i += 6
    return True

def _burn_primes(duration_seconds):
    end_time = time.time() + duration_seconds
    candidate = 10_000_019
    while time.time() < end_time:
        _is_prime(candidate)
        candidate += 1

def _worker_burn(duration_seconds, algo):
    if str(algo).lower() == 'primes':
        _burn_primes(duration_seconds)
    else:
        _burn_float(duration_seconds)

def run_cpu_burn(duration_seconds: int, cores: int, algo: str) -> None:
    """Run a CPU burn for the given duration across the requested number of cores.

    Blocking call: returns only after the burn completes.
    """
    duration_seconds = max(1, int(duration_seconds))
    try:
        max_cores = os.cpu_count() or 1
    except Exception:
        max_cores = 1
    cores = max(1, int(cores))
    if cores > max_cores:
        cores = max_cores

    # If a single core is requested, do the burn in-process to maximize blocking
    if cores == 1:
        _worker_burn(duration_seconds, algo)
        return

    # Otherwise, spawn multiple processes to utilize more CPU cores
    processes = []
    for _ in range(cores):
        proc = multiprocessing.Process(target=_worker_burn, args=(duration_seconds, algo))
        proc.start()
        processes.append(proc)

    for proc in processes:
        proc.join()

LOG_SPAM_LEVELS = ['INFO'] * 90 + ['WARN'] * 7 + ['ERROR'] * 3
LOG_SPAM_WORDS = [
    'orders', 'payments', 'checkout', 'inventory', 'shipping', 'billing',
    'session', 'cache', 'upstream', 'retry', 'timeout', 'latency', 'replica',
    'shard', 'queue', 'worker', 'flush', 'commit', 'rollback', 'webhook'
]

def _log_spam_worker(worker_id, lines_per_second, bytes_per_line, duration_seconds,
                     needle_every, needle_token, fmt):
    fd = 1
    rng = random.Random(worker_id * 7919 + os.getpid())
    end_time = time.time() + duration_seconds if duration_seconds else None
    tick_interval = 0.05
    lines_per_tick = max(1, int(lines_per_second * tick_interval)) if lines_per_second else 2000
    line_no = 0

    while end_time is None or time.time() < end_time:
        tick_start = time.time()
        buf = []
        buf_bytes = 0
        for _ in range(lines_per_tick):
            line_no += 1
            level = LOG_SPAM_LEVELS[line_no % 100]
            req_id = uuid.uuid4().hex
            word = LOG_SPAM_WORDS[rng.randrange(len(LOG_SPAM_WORDS))]
            ts = datetime.utcnow().isoformat() + 'Z'
            if fmt == 'json':
                line = json.dumps({
                    'ts': ts, 'level': level, 'worker': worker_id, 'line': line_no,
                    'req_id': req_id, 'route': f'/api/{word}',
                    'status': rng.choice([200, 200, 200, 200, 201, 204, 400, 404, 500]),
                    'duration_ms': rng.randint(1, 900),
                    'msg': f'handled {word} request'
                })
            else:
                line = (f'{ts} {level} worker={worker_id} line={line_no} req_id={req_id} '
                        f'route=/api/{word} status={rng.choice([200, 200, 200, 200, 201, 204, 400, 404, 500])} '
                        f'duration_ms={rng.randint(1, 900)} msg="handled {word} request"')
            if len(line) < bytes_per_line:
                pad_words = []
                deficit = bytes_per_line - len(line)
                while deficit > 0:
                    w = LOG_SPAM_WORDS[rng.randrange(len(LOG_SPAM_WORDS))]
                    pad_words.append(w)
                    deficit -= len(w) + 1
                line += ' pad=' + '-'.join(pad_words)
            if needle_every and line_no % needle_every == 0:
                line += f' {needle_token}-{worker_id}-{line_no}'
            line += '\n'
            encoded = line.encode()
            buf.append(encoded)
            buf_bytes += len(encoded)
            if buf_bytes >= 32768:
                os.write(fd, b''.join(buf))
                buf = []
                buf_bytes = 0
        if buf:
            os.write(fd, b''.join(buf))
        if lines_per_second:
            elapsed = time.time() - tick_start
            if elapsed < tick_interval:
                time.sleep(tick_interval - elapsed)

class LogSpamController:
    def __init__(self):
        self.processes = []
        self.config = None
        self.started_at = None

    def start(self, config):
        self.stop()
        workers = config['workers']
        per_worker_rate = (config['lines_per_second'] // workers) if config['lines_per_second'] else 0
        for worker_id in range(workers):
            proc = multiprocessing.Process(
                target=_log_spam_worker,
                args=(worker_id, per_worker_rate, config['bytes_per_line'],
                      config['duration_seconds'], config['needle_every'],
                      config['needle_token'], config['format']),
                daemon=True
            )
            proc.start()
            self.processes.append(proc)
        self.config = config
        self.started_at = time.time()

    def stop(self):
        stopped = 0
        for proc in self.processes:
            if proc.is_alive():
                proc.terminate()
                stopped += 1
        for proc in self.processes:
            proc.join(timeout=2)
        self.processes = []
        self.config = None
        self.started_at = None
        return stopped

    def status(self):
        alive = sum(1 for proc in self.processes if proc.is_alive())
        return {
            'running': alive > 0,
            'alive_workers': alive,
            'config': self.config,
            'started_seconds_ago': round(time.time() - self.started_at, 1) if self.started_at else None
        }

log_spam = LogSpamController()

# The settlement engine behind /deadlock deadlocks on purpose: it is a target for
# profilers and stack dumpers. Do not fix its locking.
SETTLEMENT_ACCOUNT_COUNT = 12
SETTLEMENT_WORKER_COUNT = 4
SETTLEMENT_TRANSFER_COUNT = 200_000
SETTLEMENT_JOURNAL_CAPACITY = 8
SETTLEMENT_CHECKPOINT_INTERVAL = 32
SETTLEMENT_VAR_SCENARIOS = 400
SETTLEMENT_FEE_BASIS_POINTS = 5

@dataclass
class SettlementAccount:
    account_id: int
    currency: str
    balance_cents: int
    lock: threading.Lock = field(default_factory=threading.Lock)

@dataclass(frozen=True)
class Transfer:
    transfer_id: int
    source_id: int
    destination_id: int
    amount_cents: int

@dataclass(frozen=True)
class JournalEntry:
    transfer: Transfer
    debited_cents: int
    credited_cents: int

class FxRates:
    def __init__(self):
        self._usd_per_unit = {'USD': 1.0, 'EUR': 1.08, 'GBP': 1.27, 'JPY': 0.0067}
        self._lock = threading.Lock()

    def usd_rate(self, currency):
        with self._lock:
            return self._usd_per_unit[currency]

    def convert(self, amount_cents, source_currency, destination_currency):
        with self._lock:
            rate = self._usd_per_unit[source_currency] / self._usd_per_unit[destination_currency]
        return int(amount_cents * rate)

    def drift_until(self, stopped):
        while not stopped.wait(0.1):
            with self._lock:
                for currency in ('EUR', 'GBP', 'JPY'):
                    self._usd_per_unit[currency] *= 1 + random.gauss(0, 0.0005)

class RiskEngine:
    def __init__(self, accounts, rates):
        self._accounts = accounts
        self._rates = rates
        self._lock = threading.Lock()
        self._value_at_risk_by_currency = {}

    def revalue_until(self, stopped):
        while not stopped.wait(0.001):
            self._revalue_portfolio()

    def value_at_risk(self):
        with self._lock:
            return dict(self._value_at_risk_by_currency)

    def _revalue_portfolio(self):
        with self._lock:
            totals = defaultdict(float)
            for account in self._accounts:
                exposure_usd = self._read_exposure_usd(account)
                totals[account.currency] += self._simulate_value_at_risk(exposure_usd)
            self._value_at_risk_by_currency = dict(totals)

    def _read_exposure_usd(self, account):
        with account.lock:
            balance_cents = account.balance_cents
        return balance_cents / 100 * self._rates.usd_rate(account.currency)

    @staticmethod
    def _simulate_value_at_risk(exposure_usd):
        losses = sorted(exposure_usd * random.gauss(0, 0.02) for _ in range(SETTLEMENT_VAR_SCENARIOS))
        return losses[int(SETTLEMENT_VAR_SCENARIOS * 0.99)]

class SettlementJournal:
    def __init__(self, risk):
        self._risk = risk
        self._pending = queue.Queue(maxsize=SETTLEMENT_JOURNAL_CAPACITY)
        self._chain_hash = hashlib.sha256()
        self.written = 0
        self.checkpoints = 0

    def append(self, entry):
        self._pending.put(entry)

    def close(self):
        self._pending.put(None)

    def write_until_closed(self):
        while (entry := self._pending.get()) is not None:
            self._write(entry)
            if self.written % SETTLEMENT_CHECKPOINT_INTERVAL == 0:
                self._checkpoint()

    def _write(self, entry):
        self._chain_hash.update(repr(entry).encode())
        self.written += 1

    def _checkpoint(self):
        value_at_risk = self._risk.value_at_risk()
        self._chain_hash.update(json.dumps(value_at_risk, sort_keys=True).encode())
        self.checkpoints += 1

class SettlementEngine:
    def __init__(self):
        self.run_id = uuid.uuid4().hex[:8]
        currencies = ('USD', 'EUR', 'GBP', 'JPY')
        self._accounts = [
            SettlementAccount(account_id, currencies[account_id % len(currencies)], 100_000_000)
            for account_id in range(SETTLEMENT_ACCOUNT_COUNT)
        ]
        self._rates = FxRates()
        self._risk = RiskEngine(self._accounts, self._rates)
        self._journal = SettlementJournal(self._risk)
        self._stopped = threading.Event()
        self._rejected_by_worker = [0] * SETTLEMENT_WORKER_COUNT

    def settle_all(self):
        self._start_thread('fx-feed', self._rates.drift_until, self._stopped)
        self._start_thread('risk-revaluer', self._risk.revalue_until, self._stopped)
        journal_writer = self._start_thread('journal-writer', self._journal.write_until_closed)
        workers = [
            self._start_thread(f'settler-{index}', self._settle_partition, index)
            for index in range(SETTLEMENT_WORKER_COUNT)
        ]
        for worker in workers:
            worker.join()
        self._journal.close()
        journal_writer.join()
        self._stopped.set()
        return {
            'run_id': self.run_id,
            'settled': self._journal.written,
            'rejected': sum(self._rejected_by_worker),
            'checkpoints': self._journal.checkpoints
        }

    def _start_thread(self, role, target, *args):
        thread = threading.Thread(target=target, args=args, name=f'{role}-{self.run_id}', daemon=True)
        thread.start()
        return thread

    def _settle_partition(self, worker_index):
        for transfer_id in range(worker_index, SETTLEMENT_TRANSFER_COUNT, SETTLEMENT_WORKER_COUNT):
            if not self._settle(self._random_transfer(transfer_id)):
                self._rejected_by_worker[worker_index] += 1

    @staticmethod
    def _random_transfer(transfer_id):
        source_id, destination_id = random.sample(range(SETTLEMENT_ACCOUNT_COUNT), 2)
        return Transfer(transfer_id, source_id, destination_id, random.randint(100, 500_000))

    def _settle(self, transfer):
        source = self._accounts[transfer.source_id]
        destination = self._accounts[transfer.destination_id]
        first, second = sorted((source, destination), key=lambda account: account.account_id)
        with first.lock, second.lock:
            return self._apply_transfer(transfer, source, destination)

    def _apply_transfer(self, transfer, source, destination):
        fee_cents = transfer.amount_cents * SETTLEMENT_FEE_BASIS_POINTS // 10_000
        debited_cents = transfer.amount_cents + fee_cents
        if source.balance_cents < debited_cents:
            return False
        credited_cents = self._rates.convert(transfer.amount_cents, source.currency, destination.currency)
        source.balance_cents -= debited_cents
        destination.balance_cents += credited_cents
        self._journal.append(JournalEntry(transfer, debited_cents, credited_cents))
        return True

class MetricsCollector:
    def __init__(self):
        self.request_count = defaultdict(int)  # Track requests by path
        self.status_codes = defaultdict(int)   # Track response status codes
        self.request_durations = []            # Track request durations
        self.last_collection_time = time.time()
        self.tracing_ids = set()               # Track unique trace IDs
        self.client_calls = defaultdict(int)   # Track calls from different clients
        
        # Initialize demo business metrics with some default values
        self.demo_metrics = {
            'sidekiq_queue_length': 42,
            'pending_audio_calls': 7,
            'active_websocket_connections': 1723,
            'cache_hit_ratio_percent': 94,
            'ai_inference_latency_ms': 150
        }
        # Simulate some changes over time
        self.update_thread = threading.Thread(target=self._update_demo_metrics, daemon=True)
        self.update_thread.start()

    def _update_demo_metrics(self):
        """Simulate changing metrics values"""
        while True:
            self.demo_metrics['sidekiq_queue_length'] += random.randint(-5, 8)
            self.demo_metrics['pending_audio_calls'] += random.randint(-2, 3)
            self.demo_metrics['active_websocket_connections'] += random.randint(-10, 15)
            self.demo_metrics['cache_hit_ratio_percent'] = min(100, max(50, 
                self.demo_metrics['cache_hit_ratio_percent'] + random.randint(-2, 2)))
            self.demo_metrics['ai_inference_latency_ms'] = max(50, min(500,
                self.demo_metrics['ai_inference_latency_ms'] + random.randint(-10, 15)))
            
            # Keep values positive
            for key in self.demo_metrics:
                self.demo_metrics[key] = max(0, self.demo_metrics[key])
            
            time.sleep(5)  # Update every 5 seconds

    def record_request(self, path, status_code, duration, headers=None):
        self.request_count[path] += 1
        self.status_codes[status_code] += 1
        self.request_durations.append(duration)
        
        # Track tracing data
        if headers and 'X-B3-TraceId' in headers:
            self.tracing_ids.add(headers['X-B3-TraceId'])
            
        # Track client calls
        if headers and 'X-Client-ID' in headers:
            self.client_calls[headers['X-Client-ID']] += 1

    def get_metrics(self):
        # Calculate average request duration
        avg_duration = sum(self.request_durations) / len(self.request_durations) if self.request_durations else 0
        
        metrics = []
        
        # Add help and type information
        metrics.extend([
            "# HELP http_requests_total Total number of HTTP requests by path",
            "# TYPE http_requests_total counter",
        ])
        
        # Request counts by path
        for path, count in self.request_count.items():
            metrics.append(f'http_requests_total{{path="{path}"}} {count}')
        
        # Status code counts
        metrics.extend([
            "# HELP response_status_total Total number of HTTP responses by status code",
            "# TYPE response_status_total counter",
        ])
        for status, count in self.status_codes.items():
            metrics.append(f'response_status_total{{code="{status}"}} {count}')
        
        # Average request duration
        metrics.extend([
            "# HELP request_duration_seconds Average request duration in seconds",
            "# TYPE request_duration_seconds gauge",
            f"request_duration_seconds {avg_duration:.3f}",
        ])
        
        # Server status metrics
        metrics.extend([
            "# HELP ready Server ready status",
            "# TYPE ready gauge",
            f"ready {1 if SimpleHandler.is_ready else 0}",
            "# HELP shutting_down Server shutdown status",
            "# TYPE shutting_down gauge",
            f"shutting_down {1 if SimpleHandler.is_shutting_down else 0}",
        ])
        
        # Add service mesh testing metrics
        metrics.extend([
            "# HELP unique_trace_ids_count Number of unique trace IDs received",
            "# TYPE unique_trace_ids_count gauge",
            f"unique_trace_ids_count {len(self.tracing_ids)}",
            
            "# HELP hostname Pod hostname",
            "# TYPE hostname gauge",
            f'hostname{{name="{HOSTNAME}"}} 1',
            
            "# HELP error_rate_percent Percentage of responses that are errors (configurable)",
            "# TYPE error_rate_percent gauge",
            f"error_rate_percent {SimpleHandler.error_rate_percent}",
            
            "# HELP latency_injection_ms Additional latency injected into responses (ms)",
            "# TYPE latency_injection_ms gauge",
            f"latency_injection_ms {SimpleHandler.latency_injection_ms}",
        ])
        
        # Client calls metrics
        metrics.extend([
            "# HELP client_calls_total Total number of calls from each client",
            "# TYPE client_calls_total counter",
        ])
        for client_id, count in self.client_calls.items():
            metrics.append(f'client_calls_total{{client_id="{client_id}"}} {count}')
        
        # Add demo business metrics
        metrics.extend([
            "# HELP sidekiq_queue_length Current length of Sidekiq queue",
            "# TYPE sidekiq_queue_length gauge",
            f"sidekiq_queue_length {self.demo_metrics['sidekiq_queue_length']}",
            
            "# HELP pending_audio_calls Number of pending audio calls",
            "# TYPE pending_audio_calls gauge",
            f"pending_audio_calls {self.demo_metrics['pending_audio_calls']}",
            
            "# HELP active_websocket_connections Number of active WebSocket connections",
            "# TYPE active_websocket_connections gauge",
            f"active_websocket_connections {self.demo_metrics['active_websocket_connections']}",
            
            "# HELP cache_hit_ratio_percent Cache hit ratio in percentage",
            "# TYPE cache_hit_ratio_percent gauge",
            f"cache_hit_ratio_percent {self.demo_metrics['cache_hit_ratio_percent']}",
            
            "# HELP ai_inference_latency_ms AI model inference latency in milliseconds",
            "# TYPE ai_inference_latency_ms gauge",
            f"ai_inference_latency_ms {self.demo_metrics['ai_inference_latency_ms']}"
        ])
        
        return "\n".join(metrics)

POEM = """
Mon enfant, ma sœur,
Songe à la douceur
D'aller là-bas vivre ensemble!
Aimer à loisir,
Aimer et mourir
Au pays qui te ressemble!
""".strip()

UPLOAD_CHUNK_BYTES = 1024 * 1024
UPLOAD_LOG_INTERVAL_BYTES = 100 * 1024 * 1024
MAX_CHUNK_HEADER_BYTES = 65536

class SimpleHandler(BaseHTTPRequestHandler):
    # Class variables
    is_ready = False
    is_shutting_down = False
    metrics = MetricsCollector()
    greeting_word = "MAN"  # Default greeting word

    # Service mesh testing properties
    error_rate_percent = 0   # % of requests that return 500 errors
    latency_injection_ms = 0  # Additional latency to inject
    trace_propagation = True  # Whether to propagate tracing headers

    # Mesh status - this is determined at startup
    in_mesh = RUNNING_IN_MESH

    @staticmethod
    def compute_pi(num_decimal_places):
        """
        Computes Pi to a specified number of decimal places using the Gauss-Legendre algorithm.
        Returns Pi as a string (e.g., "3.14159"), truncated.
        """
        # num_decimal_places is the number of digits *after* the decimal point.
        if not isinstance(num_decimal_places, int) or num_decimal_places < 1:
            # This should ideally be caught by caller validation too
            raise ValueError("Number of decimal places must be a positive integer.")

        # Precision for calculation: 1 (for '3') + num_decimal_places + guard_digits (e.g., 5)
        # This is the total number of significant digits for the decimal context.
        calc_precision = 1 + num_decimal_places + 5
        
        ctx = decimal.Context(prec=calc_precision)

        a = ctx.create_decimal(1)
        b = ctx.divide(ctx.create_decimal(1), ctx.sqrt(ctx.create_decimal(2)))
        t = ctx.divide(ctx.create_decimal(1), ctx.create_decimal(4))
        p = ctx.create_decimal(1)

        # Number of iterations for Gauss-Legendre. It converges quadratically.
        # Iterations needed is roughly log2 of the desired precision.
        iterations = math.ceil(math.log2(calc_precision))

        for _ in range(iterations):
            a_prev = a
            a = ctx.divide(ctx.add(a_prev, b), ctx.create_decimal(2))
            b = ctx.sqrt(ctx.multiply(a_prev, b))
            t = ctx.subtract(t, ctx.multiply(p, ctx.power(ctx.subtract(a_prev, a), 2)))
            p = ctx.multiply(p, ctx.create_decimal(2))

        pi_val = ctx.divide(ctx.power(ctx.add(a, b), 2), ctx.multiply(ctx.create_decimal(4), t))
        
        # Convert to string using the context's precision
        pi_full_str = str(pi_val) # e.g., "3.1415926535" if calc_precision was for that many digits

        # Truncate to "3." + num_decimal_places digits
        point_index = pi_full_str.find('.')
        if point_index == -1:
            logger.error(f"Pi computation result '{pi_full_str}' did not contain a decimal point.")
            raise ValueError("Pi computation failed to produce expected decimal format.")

        # Desired end index for slicing: point_index (start of '.') + 1 (for '.') + num_decimal_places
        end_index = point_index + 1 + num_decimal_places
        
        # Ensure the slice does not exceed the string length, though calc_precision should prevent this.
        if end_index > len(pi_full_str):
            logger.warning(
                f"Pi string '{pi_full_str}' (len {len(pi_full_str)}) might be too short for {num_decimal_places} decimal places (target end_index {end_index}). "
                f"This might happen if guard digits were insufficient or calc_precision was too low."
            )
            # Return the maximum possible based on computed string, or could raise error
            return pi_full_str 
            
        truncated_pi_str = pi_full_str[:end_index]
        
        return truncated_pi_str

    def log_request_info(self, status_code, duration):
        """Log information about the request"""
        client_ip = self.client_address[0]
        method = self.command
        path = self.path

        # Extract tracing headers for logging
        trace_id = self.headers.get('X-B3-TraceId', 'none')
        span_id = self.headers.get('X-B3-SpanId', 'none')

        logger.info(f"Request: {client_ip} - {method} {path} - Status: {status_code} - Duration: {duration:.3f}s - TraceID: {trace_id} - SpanID: {span_id}")

        # Record metrics
        self.metrics.record_request(path, status_code, duration, dict(self.headers))

    def _log_detailed_request_info(self, endpoint_name):
        """Log detailed information about the client and server for blue-green testing"""
        my_image_tag = os.environ.get('PORTER_IMAGE_TAG', 'unknown')
        client_ip = self.client_address[0]
        client_port = self.client_address[1]

        logger.info(f"[{endpoint_name.upper()}] === Detailed Request Info ===")
        logger.info(f"[{endpoint_name.upper()}] Server hostname: {HOSTNAME}")
        logger.info(f"[{endpoint_name.upper()}] Server image tag (PORTER_IMAGE_TAG): {my_image_tag}")
        logger.info(f"[{endpoint_name.upper()}] Server in mesh: {self.in_mesh}")
        logger.info(f"[{endpoint_name.upper()}] Client IP: {client_ip}")
        logger.info(f"[{endpoint_name.upper()}] Client port: {client_port}")
        logger.info(f"[{endpoint_name.upper()}] Request method: {self.command}")
        logger.info(f"[{endpoint_name.upper()}] Request path: {self.path}")
        logger.info(f"[{endpoint_name.upper()}] Request headers:")
        for header, value in self.headers.items():
            logger.info(f"[{endpoint_name.upper()}]   {header}: {value}")

    def handle_request(self, handler_func):
        """Wrapper to measure request duration and handle logging"""
        start_time = time.time()
        status_code = handler_func()
        duration = time.time() - start_time
        self.log_request_info(status_code, duration)
        return status_code

    def reject_websocket_upgrade(self):
        """Mimics a backend refusing a WebSocket upgrade.
        - /ws-reject drops the TCP connection with no HTTP response, the way a Node
          upgrade handler that calls socket.destroy() does
        - /ws-reject-401 writes a proper 401 before closing
        """
        logger.info(f"ws-reject: path={self.path} upgrade={self.headers.get('Upgrade')} from={self.client_address[0]}")
        if self.path == '/ws-reject-401':
            self.send_response(401)
            self.send_header('Content-Length', '0')
            self.send_header('Connection', 'close')
            self.end_headers()
            return 401
        self.close_connection = True
        self.connection.shutdown(socket.SHUT_RDWR)
        self.connection.close()
        return 0

    def send_json_response(self, status_code, data):
        """Helper method to send JSON response"""
        # Apply artificial latency if configured
        if SimpleHandler.latency_injection_ms > 0:
            time.sleep(SimpleHandler.latency_injection_ms / 1000.0)

        body = json.dumps(data).encode('utf-8')

        # Set response headers
        self.send_response(status_code)
        self.send_header('Content-type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Server-Host', HOSTNAME)
        
        # Add Linkerd-specific headers if we're in the mesh
        # These will ONLY be present if actually in mesh
        if SimpleHandler.in_mesh:
            self.send_header('X-Linkerd-Meshed', 'true')
            self.send_header('Server-Mesh-ID', os.environ.get('_LINKERD_PROXY_ID', 'unknown'))
        
        # Propagate tracing headers if enabled
        # We only do this in "echo mode" to help test distinguish app-level vs mesh-level
        if SimpleHandler.trace_propagation and 'X-B3-TraceId' in self.headers:
            for header in ['X-B3-TraceId', 'X-B3-SpanId', 'X-B3-ParentSpanId', 'X-B3-Sampled']:
                if header in self.headers:
                    # Add "Echo-" prefix to make it clear this is application-level echo
                    # not mesh-level propagation
                    self.send_header(f'Echo-{header}', self.headers[header])
        
        self.end_headers()
        self.wfile.write(body)
        return status_code

    @classmethod
    def prepare_server(cls, delay_seconds=10):
        """Simulate server preparation period"""
        logger.info(f"Server preparing.... will be ready in {delay_seconds} seconds")
        time.sleep(delay_seconds)
        logger.info("Server preparation complete")
        cls.is_ready = True

    @classmethod
    def start_shutdown(cls):
        """Mark server as shutting down"""
        logger.info("Received SIGTERM, starting graceful shutdown")
        cls.is_shutting_down = True
        cls.is_ready = False

    def do_GET(self):
        start_time = time.time()
        
        if self.is_shutting_down:
            self.send_json_response(503, {'status': 'shutting down'})
            self.log_request_info(503, time.time() - start_time)
            return

        # Random failure injection based on error rate
        if random.randint(1, 100) <= SimpleHandler.error_rate_percent:
            self.send_json_response(500, {'status': 'error', 'message': 'Injected failure for testing'})
            self.log_request_info(500, time.time() - start_time)
            return

        if self.path == '/healthz':
            status_code = self.send_json_response(200, {'status': 'healthy'})

        elif self.path in ('/ws-reject', '/ws-reject-401'):
            status_code = self.reject_websocket_upgrade()

        elif self.path == '/readyz':
            if self.is_ready:
                status_code = self.send_json_response(200, {'status': 'ready'})
            else:
                status_code = self.send_json_response(503, {'status': 'not ready'})
        
        elif self.path == '/config':
            # Return current configuration
            status_code = self.send_json_response(200, {
                'greeting_word': self.greeting_word,
                'error_rate_percent': self.error_rate_percent,
                'latency_injection_ms': self.latency_injection_ms,
                'trace_propagation': self.trace_propagation,
                'hostname': HOSTNAME,
                'in_mesh': self.in_mesh
            })
            
        elif self.path == '/porter-image-tag':
            # Minimal endpoint for blue/green verification
            status_code = self.send_json_response(200, {
                'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', ''),
            })
            
        # Add a mesh-specific endpoint
        elif self.path == '/mesh-status':
            mesh_info = {
                'in_mesh': self.in_mesh,
                'hostname': HOSTNAME,
                'mesh_env_vars': {
                    var: os.environ.get(var, 'not present')
                    for var in [
                        'LINKERD_PROXY_IDENTITY_DIR',
                        'LINKERD_PROXY_CONTROL_URL',
                        'LINKERD_PROXY_ADMIN_LISTEN_ADDR',
                        '_LINKERD_PROXY_ID'
                    ]
                }
            }
            
            # Check if we can access the Linkerd proxy API (only available if in mesh)
            try:
                req = urllib.request.Request('http://localhost:4191/ready')
                req.add_header('User-Agent', 'python-mesh-test')
                with urllib.request.urlopen(req, timeout=0.5) as response:
                    mesh_info['proxy_ready'] = response.read().decode('utf-8').strip() == 'proxy is ready'
            except Exception as e:
                mesh_info['proxy_ready'] = False
                mesh_info['proxy_error'] = str(e)
                
            status_code = self.send_json_response(200, mesh_info)
            
        # Add a special endpoint that doesn't echo headers
        elif self.path == '/no-echo':
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.send_header('X-Server-Host', HOSTNAME)
            
            # Only add mesh headers if in mesh - never echo client headers here
            if SimpleHandler.in_mesh:
                self.send_header('X-Linkerd-Meshed', 'true')
            
            self.end_headers()
            self.wfile.write(json.dumps({
                'status': 'success',
                'echo_disabled': True,
                'in_mesh': self.in_mesh
            }).encode('utf-8'))
            status_code = 200
        elif self.path == '/headers-echo':
            # Echo all request headers and client info - useful for testing header manipulation
            # and upstream context (real IP header) configurations
            request_headers = dict(self.headers)

            # Determine perceived client IP based on various headers
            # Priority: X-Real-IP > X-Forwarded-For > direct connection
            perceived_ip = self.client_address[0]
            ip_source = "direct"

            if 'X-Real-IP' in request_headers:
                perceived_ip = request_headers['X-Real-IP']
                ip_source = "X-Real-IP"
            elif 'X-Forwarded-For' in request_headers:
                # Take first IP from X-Forwarded-For chain
                perceived_ip = request_headers['X-Forwarded-For'].split(',')[0].strip()
                ip_source = "X-Forwarded-For"
            elif 'CF-Connecting-IP' in request_headers:
                perceived_ip = request_headers['CF-Connecting-IP']
                ip_source = "CF-Connecting-IP"
            elif 'True-Client-IP' in request_headers:
                perceived_ip = request_headers['True-Client-IP']
                ip_source = "True-Client-IP"

            status_code = self.send_json_response(200, {
                'status': 'success',
                'hostname': HOSTNAME,
                'request_headers': request_headers,
                'client_info': {
                    'direct_ip': self.client_address[0],
                    'direct_port': self.client_address[1],
                    'perceived_ip': perceived_ip,
                    'ip_source': ip_source
                }
            })

        # ============================================================
        # Dedicated test endpoints for advanced networking testing
        # Each endpoint is specific to a test type for easy log filtering
        # Usage: grep "GET /test/timeout" in nginx logs
        # ============================================================

        elif self.path == '/test/connectivity':
            # Dedicated endpoint for connectivity tests
            logger.info("[TEST:CONNECTIVITY] Health check request")
            status_code = self.send_json_response(200, {
                'test': 'connectivity',
                'status': 'healthy',
                'hostname': HOSTNAME
            })

        elif self.path.startswith('/test/timeout'):
            # Dedicated endpoint for timeout tests
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            delay_param = query_params.get('seconds', ["0"])[0]

            try:
                delay_seconds = int(delay_param)
                if delay_seconds < 0 or delay_seconds > 300:
                    raise ValueError()
            except ValueError:
                status_code = self.send_json_response(400, {
                    'test': 'timeout',
                    'status': 'error',
                    'message': 'seconds must be an integer between 0 and 300'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return

            logger.info(f"[TEST:TIMEOUT] Delaying response for {delay_seconds}s")
            time.sleep(delay_seconds)
            logger.info(f"[TEST:TIMEOUT] Delay complete")

            status_code = self.send_json_response(200, {
                'test': 'timeout',
                'status': 'success',
                'delayed_seconds': delay_seconds,
                'hostname': HOSTNAME
            })

        elif self.path == '/test/body-size':
            # Dedicated endpoint for body size tests (POST only)
            status_code = self.send_json_response(405, {
                'test': 'body-size',
                'status': 'error',
                'message': 'Use POST method with request body to test body size limits'
            })

        elif self.path.startswith('/test/buffering'):
            # Dedicated endpoint for buffer size tests
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            size_kb = int(query_params.get('size_kb', ['32'])[0])

            logger.info(f"[TEST:BUFFERING] Sending {size_kb}KB of headers")

            header_size = size_kb * 1024
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.send_header('X-Server-Host', HOSTNAME)

            chunk_size = 8000
            num_headers = (header_size + chunk_size - 1) // chunk_size

            for i in range(num_headers):
                remaining = header_size - (i * chunk_size)
                this_size = min(chunk_size, remaining)
                if this_size > 0:
                    self.send_header(f'X-Buffer-Test-{i}', 'X' * this_size)

            self.end_headers()
            response_data = {
                'test': 'buffering',
                'status': 'success',
                'header_size_kb': size_kb,
                'num_headers': num_headers,
                'hostname': HOSTNAME
            }
            self.wfile.write(json.dumps(response_data).encode('utf-8'))
            status_code = 200

        elif self.path == '/test/session-affinity':
            # Dedicated endpoint for session affinity tests
            logger.info(f"[TEST:SESSION-AFFINITY] Request from client, serving from {HOSTNAME}")
            status_code = self.send_json_response(200, {
                'test': 'session-affinity',
                'status': 'success',
                'hostname': HOSTNAME,
                'pod_id': HOSTNAME
            })

        elif self.path == '/test/rate-limit':
            # Dedicated endpoint for rate limit tests
            logger.info("[TEST:RATE-LIMIT] Rate limit test request")
            status_code = self.send_json_response(200, {
                'test': 'rate-limit',
                'status': 'success',
                'hostname': HOSTNAME
            })

        elif self.path == '/test/firewall':
            # Dedicated endpoint for firewall tests
            client_ip = self.client_address[0]
            x_forwarded_for = self.headers.get('X-Forwarded-For', '')
            x_real_ip = self.headers.get('X-Real-IP', '')

            logger.info(f"[TEST:FIREWALL] Request from {client_ip}, XFF={x_forwarded_for}, XRI={x_real_ip}")
            status_code = self.send_json_response(200, {
                'test': 'firewall',
                'status': 'allowed',
                'client_ip': client_ip,
                'x_forwarded_for': x_forwarded_for,
                'x_real_ip': x_real_ip,
                'hostname': HOSTNAME
            })

        elif self.path == '/test/headers':
            # Dedicated endpoint for header manipulation tests
            request_headers = dict(self.headers)
            logger.info(f"[TEST:HEADERS] Received {len(request_headers)} headers")
            status_code = self.send_json_response(200, {
                'test': 'headers',
                'status': 'success',
                'request_headers': request_headers,
                'hostname': HOSTNAME
            })

        elif self.path == '/test/compression':
            # Dedicated endpoint for compression tests
            # Returns a large JSON payload that should be compressed
            logger.info("[TEST:COMPRESSION] Sending compressible response")

            # Generate a large, compressible payload
            large_data = {
                'test': 'compression',
                'status': 'success',
                'hostname': HOSTNAME,
                'padding': 'x' * 2000,  # Ensure response is large enough
                'repeated': ['compression test data'] * 100
            }
            status_code = self.send_json_response(200, large_data)

        elif self.path.startswith('/test/redirect'):
            # Dedicated endpoint for redirect tests
            # This endpoint just acknowledges it was reached (redirect didn't happen)
            host_header = self.headers.get('Host', '')
            logger.info(f"[TEST:REDIRECT] Request reached with Host={host_header}")
            status_code = self.send_json_response(200, {
                'test': 'redirect',
                'status': 'no_redirect',
                'host_header': host_header,
                'message': 'Request reached server without redirect',
                'hostname': HOSTNAME
            })

        # ============================================================
        # End of dedicated test endpoints
        # ============================================================

        elif self.path == '/download':
            file_path = 'large_file.dat'
            if os.path.exists(file_path):
                try:
                    with open(file_path, 'rb') as f:
                        # Get file stats using the valid file descriptor
                        fs = os.fstat(f.fileno())

                        # Send headers *before* sending the body
                        self.send_response(200)
                        self.send_header('Content-type', 'application/octet-stream')
                        self.send_header('Content-Disposition', f'attachment; filename="{os.path.basename(file_path)}"')
                        self.send_header("Content-Length", str(fs.st_size))
                        self.end_headers()

                        # Stream the file content using the same file object
                        shutil.copyfileobj(f, self.wfile)

                    status_code = 200 # Mark success

                except Exception as e:
                    logger.error(f"Error during file download {file_path}: {e}\n{traceback.format_exc()}")
                    # We might not be able to send a proper error response if headers were partially sent
                    # Best effort: Log it. The connection will likely be broken.
                    status_code = 500 # For logging purposes
            else:
                status_code = self.send_json_response(404, {'status': 'error', 'message': 'Large file not found'})
            
        elif self.path == '/oom':
            # OOM test endpoint
            logger.info("Received OOM request. Starting aggressive memory allocation.")
            memory_blocks = []
            chunk_size_mb = 100 # Size of each memory chunk in MB
            chunk_size = chunk_size_mb * 1024 * 1024  # Convert MB to bytes
            
            try:
                while True:
                    memory_blocks.append(bytearray(chunk_size))
                    # Optional: Add a small delay or log memory usage if needed before crash
                    # time.sleep(0.01) 
                    
            except MemoryError:
                logger.error("MemoryError triggered by OOM endpoint.")
                # Attempt to send a response, though it might fail
                status_code = 500 # Or a specific OOM status if appropriate/possible
                try:
                    self.send_json_response(status_code, {'status': 'error', 'message': 'Out of Memory'})
                except Exception as e:
                    logger.error(f"Failed to send OOM response: {e}")
                # The process will likely terminate shortly after
                
            except Exception as e:
                 logger.error(f"Unexpected error during OOM allocation: {e}")
                 status_code = 500
                 self.send_json_response(status_code, {'status': 'error', 'message': f'Unexpected error: {e}'})

            # Log the request info even if response failed
            # Note: Duration might be short if it crashes quickly
            self.log_request_info(status_code, time.time() - start_time)

        elif self.path.startswith('/pi'):
            parsed = urlparse(self.path)
            if parsed.path != '/pi':
                status_code = self.send_json_response(404, {'status': 'not found'})
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            query_params = parse_qs(parsed.query)
            digits_param = query_params.get('digits', [None])[0]
            
            if not digits_param:
                status_code = self.send_json_response(400, {'status': 'error', 'message': 'Missing digits parameter'})
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            try:
                digits = int(digits_param)
                if digits < 1 or digits > 10000: # Max 1000 digits for performance
                    raise ValueError()
            except ValueError:
                status_code = self.send_json_response(400, {
                    'status': 'error', 
                    'message': 'Digits must be an integer between 1 and 1000'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            try:
                pi_value = SimpleHandler.compute_pi(digits)
            except ValueError as e: # Catch errors from compute_pi (e.g., unexpected format)
                logger.error(f"Error computing pi for {digits} digits: {e}")
                status_code = self.send_json_response(500, {'status': 'error', 'message': f'Error computing Pi: {e}'})
                self.log_request_info(status_code, time.time() - start_time)
                return
            except Exception as e: # Catch any other unexpected errors
                logger.error(f"Unexpected error computing pi for {digits} digits: {e}\n{traceback.format_exc()}")
                status_code = self.send_json_response(500, {'status': 'error', 'message': 'Unexpected server error during Pi computation'})
                self.log_request_info(status_code, time.time() - start_time)
                return

            status_code = self.send_json_response(200, {
                'pi': pi_value,
                'digits': digits,
                'hostname': HOSTNAME
            })
            self.log_request_info(status_code, time.time() - start_time)
            # Explicitly return after handling /pi to prevent falling through
            return

        elif self.path.startswith('/firewall-self-test'):
            # Test endpoint that makes a request to itself through the ingress
            # The pod's IP won't be in the allowlist, so it should get 403
            # This allows testing BOTH allowed (external) and blocked (internal) scenarios

            # Get the ingress URL from query param or Host header
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            host = query_params.get('host', [self.headers.get('Host', '')])[0]

            if not host:
                status_code = self.send_json_response(400, {
                    'status': 'error',
                    'message': 'No host specified. Pass ?host=your-domain.com or ensure Host header is set'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return

            # Make request back through the ingress (HTTPS)
            ingress_url = f"https://{host}/healthz"

            logger.info(f"[FIREWALL-SELF-TEST] Pod {HOSTNAME} making request to {ingress_url}")

            try:
                import ssl
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE

                req = urllib.request.Request(ingress_url)
                req.add_header('User-Agent', 'firewall-self-test-from-pod')

                with urllib.request.urlopen(req, timeout=10, context=context) as resp:
                    internal_status = resp.getcode()

                status_code = self.send_json_response(200, {
                    'status': 'unexpected',
                    'internal_request_status': internal_status,
                    'ingress_url': ingress_url,
                    'pod_hostname': HOSTNAME,
                    'message': 'Internal request succeeded (200) - pod IP may be in allowlist or firewall not enforced'
                })

            except urllib.error.HTTPError as e:
                blocked = e.code == 403
                status_code = self.send_json_response(200, {
                    'status': 'success' if blocked else 'unexpected',
                    'internal_request_status': e.code,
                    'ingress_url': ingress_url,
                    'pod_hostname': HOSTNAME,
                    'blocked': blocked,
                    'message': 'Firewall correctly blocked pod IP!' if blocked else f'Got {e.code} (expected 403 for blocked)'
                })

            except Exception as e:
                logger.error(f"[FIREWALL-SELF-TEST] Error: {e}")
                status_code = self.send_json_response(200, {
                    'status': 'error',
                    'error': str(e),
                    'ingress_url': ingress_url,
                    'pod_hostname': HOSTNAME
                })

            self.log_request_info(status_code, time.time() - start_time)
            return

        elif self.path.startswith('/large-headers'):
            # Test endpoint for buffer size testing
            # Returns headers that exceed the configured proxy-buffer-size
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            size_kb = int(query_params.get('size_kb', ['100'])[0])  # Default 100KB

            # Each header value will be padded to create large total header size
            # nginx proxy-buffer-size must accommodate all response headers
            header_size = size_kb * 1024

            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.send_header('X-Server-Host', HOSTNAME)

            # Add large custom headers to test buffer limits
            # Split into multiple headers to avoid single-header limits
            chunk_size = 8000  # ~8KB per header value (safe under typical limits)
            num_headers = (header_size + chunk_size - 1) // chunk_size

            for i in range(num_headers):
                remaining = header_size - (i * chunk_size)
                this_size = min(chunk_size, remaining)
                if this_size > 0:
                    self.send_header(f'X-Large-Header-{i}', 'X' * this_size)

            self.end_headers()
            response_data = {
                'status': 'success',
                'header_size_kb': size_kb,
                'num_headers': num_headers,
                'hostname': HOSTNAME
            }
            self.wfile.write(json.dumps(response_data).encode('utf-8'))
            status_code = 200
            self.log_request_info(status_code, time.time() - start_time)
            return

        elif self.path.startswith('/delay'):
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            delay_param = query_params.get('seconds', ["10"])[0]

            try:
                delay_seconds = int(delay_param)
                if delay_seconds < 0 or delay_seconds > 300:
                    raise ValueError()
            except ValueError:
                status_code = self.send_json_response(400, {
                    'status': 'error',
                    'message': 'seconds must be an integer between 0 and 300'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return

            logger.info(f"[DELAY] sleeping for {delay_seconds}s")
            time.sleep(delay_seconds)
            logger.info(f"[DELAY] done sleeping")

            status_code = self.send_json_response(200, {
                'status': 'success',
                'delayed_seconds': delay_seconds,
                'hostname': HOSTNAME
            })
            self.log_request_info(status_code, time.time() - start_time)
            return

        elif self.path.startswith('/cpu-burn'):
            parsed = urlparse(self.path)
            query_params = parse_qs(parsed.query)
            duration_param = query_params.get('duration', ["30"])[0]
            cores_param = query_params.get('cores', [str(os.cpu_count() or 1)])[0]
            algo_param = query_params.get('algo', ["float"])[0]

            try:
                duration = int(duration_param)
                cores = int(cores_param)
                if duration <= 0 or cores <= 0:
                    raise ValueError()
            except Exception:
                status_code = self.send_json_response(400, {
                    'status': 'error',
                    'message': 'Invalid parameters: duration and cores must be positive integers'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return

            logger.info(f"[CPU-BURN] starting duration={duration}s cores={cores} algo={algo_param}")
            run_cpu_burn(duration, cores, algo_param)
            logger.info(f"[CPU-BURN] finished duration={duration}s cores={cores} algo={algo_param}")

            status_code = self.send_json_response(200, {
                'status': 'completed',
                'duration_seconds': duration,
                'cores': min(cores, os.cpu_count() or 1),
                'algo': algo_param,
                'hostname': HOSTNAME
            })
            self.log_request_info(status_code, time.time() - start_time)
            return

        elif self.path == '/deadlock':
            engine = SettlementEngine()
            logger.info(f"Settlement run {engine.run_id} started in pid {os.getpid()}")
            self.handle_request(lambda: self.send_json_response(200, engine.settle_all()))

        elif self.path == '/test_bg':
            self._log_detailed_request_info("test_bg")
            partner_service = os.environ.get('PORTER_PARTNER_SERVICE', '')

            if not partner_service:
                status_code = self.send_json_response(500, {
                    'status': 'error',
                    'message': 'PORTER_PARTNER_SERVICE environment variable not set',
                    'hostname': HOSTNAME,
                    'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', 'unknown')
                })
                self.log_request_info(status_code, time.time() - start_time)
                return

            partner_url = f"{partner_service.rstrip('/')}/from_partner"
            logger.info(f"[TEST_BG] Forwarding request to partner at: {partner_url}")

            try:
                req = urllib.request.Request(partner_url)
                req.add_header('User-Agent', 'porter-test-bg')
                req.add_header('X-Forwarded-From', HOSTNAME)
                req.add_header('X-Original-Client', self.client_address[0])
                req.add_header('X-Porter-Image-Tag', os.environ.get('PORTER_IMAGE_TAG', 'unknown'))

                with urllib.request.urlopen(req, timeout=10) as resp:
                    partner_status = getattr(resp, 'status', None) or resp.getcode()
                    partner_body = resp.read().decode('utf-8', errors='replace')
                    partner_headers = dict(resp.headers)

                try:
                    partner_data = json.loads(partner_body)
                except Exception:
                    partner_data = {'raw_response': partner_body}

                logger.info(f"[TEST_BG] Partner response: status={partner_status} data={partner_data}")

                status_code = self.send_json_response(200, {
                    'status': 'success',
                    'hostname': HOSTNAME,
                    'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', 'unknown'),
                    'partner_service': partner_service,
                    'partner_response': {
                        'status': partner_status,
                        'data': partner_data,
                        'headers': partner_headers
                    }
                })
            except urllib.error.HTTPError as e:
                logger.error(f"[TEST_BG] Partner HTTP error: {e.code} - {e.reason}")
                status_code = self.send_json_response(502, {
                    'status': 'error',
                    'message': f'Partner returned HTTP {e.code}: {e.reason}',
                    'hostname': HOSTNAME,
                    'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', 'unknown'),
                    'partner_service': partner_service
                })
            except urllib.error.URLError as e:
                logger.error(f"[TEST_BG] Partner connection error: {e.reason}")
                status_code = self.send_json_response(502, {
                    'status': 'error',
                    'message': f'Failed to connect to partner: {e.reason}',
                    'hostname': HOSTNAME,
                    'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', 'unknown'),
                    'partner_service': partner_service
                })
            except Exception as e:
                logger.error(f"[TEST_BG] Unexpected error contacting partner: {e}")
                status_code = self.send_json_response(500, {
                    'status': 'error',
                    'message': f'Unexpected error: {str(e)}',
                    'hostname': HOSTNAME,
                    'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', 'unknown')
                })

            self.log_request_info(status_code, time.time() - start_time)
            return

        elif self.path == '/from_partner':
            self._log_detailed_request_info("from_partner")

            forwarded_from = self.headers.get('X-Forwarded-From', 'unknown')
            original_client = self.headers.get('X-Original-Client', 'unknown')
            partner_image_tag = self.headers.get('X-Porter-Image-Tag', 'unknown')

            logger.info(f"[FROM_PARTNER] Request received from partner: {forwarded_from}")
            logger.info(f"[FROM_PARTNER] Original client: {original_client}")
            logger.info(f"[FROM_PARTNER] Partner image tag: {partner_image_tag}")
            logger.info(f"[FROM_PARTNER] My image tag: {os.environ.get('PORTER_IMAGE_TAG', 'unknown')}")

            status_code = self.send_json_response(200, {
                'status': 'success',
                'hostname': HOSTNAME,
                'porter_image_tag': os.environ.get('PORTER_IMAGE_TAG', 'unknown'),
                'received_from_partner': forwarded_from,
                'original_client': original_client,
                'partner_image_tag': partner_image_tag
            })
            self.log_request_info(status_code, time.time() - start_time)
            return

        elif self.path == '/logspam/status':
            status_code = self.send_json_response(200, log_spam.status())

        elif self.path.startswith('/run/'):
            # Extract model ID from path: /run/{model_id}
            path_parts = self.path.strip('/').split('/')
            if len(path_parts) == 2 and path_parts[0] == 'run':
                model_id = path_parts[1]
                pod_name = os.environ.get('PORTER_POD_NAME', HOSTNAME)
                status_code = self.send_json_response(200, {
                    'model_id': model_id,
                    'pod_name': pod_name,
                    'hostname': HOSTNAME,
                    'status': 'success'
                })
            else:
                status_code = self.send_json_response(404, {'status': 'not found'})
            
        elif self.path.startswith('/audio'):
            if not redis_client:
                status_code = self.send_json_response(503, {
                    'status': 'error',
                    'message': 'Redis not available - audio processing is disabled'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            parsed = urlparse(self.path)
            path_parts = parsed.path.strip('/').split('/')
            
            if len(path_parts) == 2 and path_parts[0] == 'audio' and path_parts[1] == 'upload':
                # This should be a POST request - return method not allowed for GET
                status_code = self.send_json_response(405, {
                    'status': 'error',
                    'message': 'Method not allowed. Use POST to upload audio.'
                })
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            elif len(path_parts) == 3 and path_parts[0] == 'audio' and path_parts[1] == 'status':
                # GET /audio/status/{job_id}
                job_id = path_parts[2]
                
                try:
                    # Check job status in Redis
                    status = redis_client.get(f"audio:job:{job_id}:status")
                    if not status:
                        status_code = self.send_json_response(404, {
                            'status': 'error',
                            'message': f'Job {job_id} not found'
                        })
                    else:
                        metadata = redis_client.get(f"audio:job:{job_id}:metadata")
                        response_data = {
                            'job_id': job_id,
                            'status': status,
                            'hostname': HOSTNAME
                        }
                        
                        if metadata:
                            import json as json_module
                            response_data['metadata'] = json_module.loads(metadata)
                        
                        if status == 'failed':
                            error = redis_client.get(f"audio:job:{job_id}:error")
                            if error:
                                response_data['error'] = error
                        
                        status_code = self.send_json_response(200, response_data)
                
                except Exception as e:
                    logger.error(f"Error checking job status: {e}")
                    status_code = self.send_json_response(500, {
                        'status': 'error',
                        'message': 'Internal server error'
                    })
                
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            elif len(path_parts) == 3 and path_parts[0] == 'audio' and path_parts[1] == 'result':
                # GET /audio/result/{job_id}
                job_id = path_parts[2]
                
                try:
                    status = redis_client.get(f"audio:job:{job_id}:status")
                    if not status:
                        status_code = self.send_json_response(404, {
                            'status': 'error',
                            'message': f'Job {job_id} not found'
                        })
                    elif status != 'completed':
                        status_code = self.send_json_response(400, {
                            'status': 'error',
                            'message': f'Job {job_id} is not completed yet. Status: {status}'
                        })
                    else:
                        # Get result data
                        result_data = redis_client.get(f"audio:job:{job_id}:result")
                        if result_data:
                            # Return as audio file
                            audio_bytes = base64.b64decode(result_data)
                            self.send_response(200)
                            self.send_header('Content-Type', 'audio/wav')
                            self.send_header('Content-Disposition', f'attachment; filename="processed_{job_id}.wav"')
                            self.send_header('Content-Length', str(len(audio_bytes)))
                            self.end_headers()
                            self.wfile.write(audio_bytes)
                            status_code = 200
                        else:
                            status_code = self.send_json_response(404, {
                                'status': 'error',
                                'message': 'Result data not found'
                            })
                
                except Exception as e:
                    logger.error(f"Error retrieving job result: {e}")
                    status_code = self.send_json_response(500, {
                        'status': 'error',
                        'message': 'Internal server error'
                    })
                
                self.log_request_info(status_code, time.time() - start_time)
                return
            
            else:
                status_code = self.send_json_response(404, {'status': 'not found'})
                self.log_request_info(status_code, time.time() - start_time)
                return

        else:
            if self.is_ready:
                # Apply artificial latency if configured
                if SimpleHandler.latency_injection_ms > 0:
                    time.sleep(SimpleHandler.latency_injection_ms / 1000.0)
                    
                self.send_response(200)
                self.send_header('Content-type', 'text/html')
                self.send_header('X-Server-Host', HOSTNAME)
                
                # Add Linkerd-specific headers if we're in the mesh
                if SimpleHandler.in_mesh:
                    self.send_header('X-Linkerd-Meshed', 'true')
                
                # Propagate tracing headers if enabled
                if SimpleHandler.trace_propagation and 'X-B3-TraceId' in self.headers:
                    for header in ['X-B3-TraceId', 'X-B3-SpanId', 'X-B3-ParentSpanId', 'X-B3-Sampled']:
                        if header in self.headers:
                            # Add "Echo-" prefix to make it clear this is application-level echo
                            self.send_header(f'Echo-{header}', self.headers[header])
                
                self.end_headers()
                poem_html = POEM.replace('\n', '<br>')
                html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <style>
        body {{
            font-family: Georgia, serif;
            margin: 0;
            padding: 40px;
            min-height: calc(100vh - 80px);
            position: relative;
        }}
        .poem {{
            font-size: 1.4em;
            line-height: 1.8;
            font-style: italic;
            max-width: 600px;
        }}
        .server-info {{
            position: fixed;
            bottom: 20px;
            right: 20px;
            font-family: monospace;
            font-size: 0.75em;
            color: #666;
            text-align: right;
        }}
    </style>
</head>
<body>
    <div class="poem">{poem_html}</div>
    <div class="server-info">
        {HOSTNAME}<br>
        mesh: {self.in_mesh}
    </div>
</body>
</html>"""
                self.wfile.write(html.encode('utf-8'))
                status_code = 200
            else:
                status_code = self.send_json_response(503, {'status': 'server is initializing'})

        self.log_request_info(status_code, time.time() - start_time)
    
    def do_POST(self):
        start_time = time.time()
        
        if self.is_shutting_down:
            status_code = self.send_json_response(503, {'status': 'shutting down'})
            self.log_request_info(status_code, time.time() - start_time)
            return
            
        if not self.is_ready:
            status_code = self.send_json_response(503, {'status': 'server is initializing'})
            self.log_request_info(status_code, time.time() - start_time)
            return
            
        # Random failure injection based on error rate
        if random.randint(1, 100) <= SimpleHandler.error_rate_percent:
            self.send_json_response(500, {'status': 'error', 'message': 'Injected failure for testing'})
            self.log_request_info(500, time.time() - start_time)
            return

        # Echo back exactly what the server parsed from a form body, byte for byte.
        # Used to observe how a backend parser handles a request body independently
        # of any upstream web application firewall.
        if self.path == '/echo-form':
            length = int(self.headers.get('Content-Length', 0))
            raw_body = self.rfile.read(length) if length > 0 else b''
            fields = self._parse_form_body(raw_body, self.headers.get('Content-Type', ''))
            status_code = self.send_json_response(200, {
                'status': 'success',
                'content_type': self.headers.get('Content-Type', ''),
                'fields': fields,
                'hostname': HOSTNAME
            })
            self.log_request_info(status_code, time.time() - start_time)
            return

        # Streaming upload sink. The body is read in fixed-size chunks and discarded, so an
        # upload of any size is received without the memory footprint of buffering it.
        if self.path == '/upload':
            self.handle_upload(start_time)
            return

        # Get request content
        content_length = int(self.headers.get('Content-Length', 0))
        post_data = self.rfile.read(content_length).decode('utf-8') if content_length > 0 else '{}'
            
        try:
            data = json.loads(post_data)
            
            # Dedicated endpoint for body size tests
            if self.path == '/test/body-size':
                body_size = len(post_data.encode('utf-8'))
                logger.info(f"[TEST:BODY-SIZE] Received {body_size} bytes")
                status_code = self.send_json_response(200, {
                    'test': 'body-size',
                    'status': 'success',
                    'received_bytes': body_size,
                    'hostname': HOSTNAME
                })

            # Process POST request to update greeting word
            elif self.path == '/update-greeting':
                if 'word' in data and isinstance(data['word'], str) and data['word'].strip():
                    # Update the class variable to change greeting for all instances
                    SimpleHandler.greeting_word = data['word'].strip()
                    status_code = self.send_json_response(200, {
                        'status': 'success', 
                        'message': f'Greeting updated to: {SimpleHandler.greeting_word}',
                        'hostname': HOSTNAME
                    })
                else:
                    status_code = self.send_json_response(400, {
                        'status': 'error',
                        'message': 'Invalid request: "word" field is required and must be a non-empty string'
                    })
            
            # Configure error rate
            elif self.path == '/config/error-rate':
                if 'percent' in data and isinstance(data['percent'], (int, float)) and 0 <= data['percent'] <= 100:
                    SimpleHandler.error_rate_percent = data['percent']
                    status_code = self.send_json_response(200, {
                        'status': 'success',
                        'message': f'Error rate updated to: {SimpleHandler.error_rate_percent}%',
                        'hostname': HOSTNAME
                    })
                else:
                    status_code = self.send_json_response(400, {
                        'status': 'error',
                        'message': 'Invalid request: "percent" field must be a number between 0 and 100'
                    })
            
            # Configure latency injection
            elif self.path == '/config/latency':
                if 'ms' in data and isinstance(data['ms'], (int, float)) and data['ms'] >= 0:
                    SimpleHandler.latency_injection_ms = data['ms']
                    status_code = self.send_json_response(200, {
                        'status': 'success',
                        'message': f'Latency injection updated to: {SimpleHandler.latency_injection_ms}ms',
                        'hostname': HOSTNAME
                    })
                else:
                    status_code = self.send_json_response(400, {
                        'status': 'error',
                        'message': 'Invalid request: "ms" field must be a non-negative number'
                    })
                    
            # Configure tracing behavior
            elif self.path == '/config/tracing':
                if 'enabled' in data and isinstance(data['enabled'], bool):
                    SimpleHandler.trace_propagation = data['enabled']
                    status_code = self.send_json_response(200, {
                        'status': 'success',
                        'message': f'Trace propagation {"enabled" if SimpleHandler.trace_propagation else "disabled"}',
                        'hostname': HOSTNAME
                    })
                else:
                    status_code = self.send_json_response(400, {
                        'status': 'error',
                        'message': 'Invalid request: "enabled" field must be a boolean'
                    })
            
            elif self.path == '/logspam/start':
                config = {
                    'lines_per_second': int(data.get('lines_per_second', 10000)),
                    'bytes_per_line': int(data.get('bytes_per_line', 200)),
                    'duration_seconds': int(data.get('duration_seconds', 300)),
                    'workers': max(1, int(data.get('workers', 1))),
                    'needle_every': int(data.get('needle_every', 0)),
                    'needle_token': str(data.get('needle_token', 'NEEDLE')),
                    'format': str(data.get('format', 'plain'))
                }
                if config['lines_per_second'] < 0 or config['bytes_per_line'] < 50 or config['duration_seconds'] < 0:
                    status_code = self.send_json_response(400, {
                        'status': 'error',
                        'message': 'lines_per_second must be >= 0 (0 = unthrottled), bytes_per_line >= 50, duration_seconds >= 0 (0 = until stopped)'
                    })
                else:
                    log_spam.start(config)
                    logger.info(f"[LOGSPAM] started: {config}")
                    status_code = self.send_json_response(200, {
                        'status': 'started',
                        'hostname': HOSTNAME,
                        'config': config
                    })

            elif self.path == '/logspam/stop':
                stopped = log_spam.stop()
                logger.info(f"[LOGSPAM] stopped {stopped} workers")
                status_code = self.send_json_response(200, {
                    'status': 'stopped',
                    'stopped_workers': stopped,
                    'hostname': HOSTNAME
                })

            # Audio upload endpoint
            elif self.path == '/audio/upload':
                if not redis_client:
                    status_code = self.send_json_response(503, {
                        'status': 'error',
                        'message': 'Redis not available - audio processing is disabled'
                    })
                else:
                    try:
                        processed_audio_data_b64 = None
                        
                        if 'audio_data' in data and data['audio_data']:
                            base64_input_audio = data['audio_data']
                            
                            try:
                                # base64_input_audio is a large string from the JSON.
                                decoded_audio_bytes = base64.b64decode(base64_input_audio)
                                original_decoded_size = len(decoded_audio_bytes) # For logging

                                # Wrap decoded_audio_bytes in a stream for pydub
                                audio_file_stream = io.BytesIO(decoded_audio_bytes)
                                # Since the data is now in audio_file_stream's buffer,
                                # we can release the reference to decoded_audio_bytes.
                                del decoded_audio_bytes 
                                
                                # Load audio using pydub and process it.
                                # Reassigning to the same variable name helps ensure previous segments are eligible for GC.
                                audio_segment = AudioSegment.from_file(audio_file_stream)
                                audio_file_stream.close() # Close the BytesIO stream once pydub has read from it.
                                
                                audio_segment = audio_segment.set_channels(1)
                                audio_segment = audio_segment.set_frame_rate(44100)
                                audio_segment = audio_segment.set_sample_width(2) # Final processed segment
                                
                                # Get raw PCM data from the final processed segment
                                raw_pcm_data = audio_segment.raw_data
                                processed_pcm_size = len(raw_pcm_data) # For logging
                                # The data from audio_segment is now in raw_pcm_data.
                                # We can release the reference to the pydub AudioSegment object.
                                del audio_segment
                                
                                # Base64 encode the processed PCM data for Redis
                                processed_audio_data_b64 = base64.b64encode(raw_pcm_data).decode('utf-8')
                                # The data from raw_pcm_data is now in processed_audio_data_b64.
                                # We can release the reference to raw_pcm_data.
                                del raw_pcm_data
                                
                                logger.info(f"Processed uploaded audio. Original decoded size: {original_decoded_size}, Processed PCM size: {processed_pcm_size}")

                            except Exception as pydub_error:
                                logger.error(f"Error processing uploaded audio file with pydub: {pydub_error}")
                                logger.error(traceback.format_exc())
                                status_code = self.send_json_response(400, {
                                    'status': 'error',
                                    'message': f'Invalid or unsupported audio file format: {str(pydub_error)}'
                                })
                                self.log_request_info(status_code, time.time() - start_time)
                                return

                        else:
                            # Generate a simple test tone if no audio_data provided
                            # This part might be less useful now but kept for compatibility
                            import numpy as np
                            sample_rate = 44100
                            duration_s = data.get('duration', 2.0)  # seconds
                            frequency_hz = data.get('frequency', 440.0)  # Hz (A4)
                            
                            t = np.linspace(0, duration_s, int(sample_rate * duration_s), endpoint=False)
                            audio_signal_np = np.sin(2 * np.pi * frequency_hz * t)
                            
                            # Convert to 16-bit PCM
                            audio_signal_int16 = (audio_signal_np * 32767).astype(np.int16)
                            processed_audio_data_b64 = base64.b64encode(audio_signal_int16.tobytes()).decode('utf-8')
                            logger.info("Generated synthetic audio tone.")

                        if not processed_audio_data_b64:
                            logger.error("No audio data (uploaded or synthetic) to process.")
                            status_code = self.send_json_response(500, {
                                'status': 'error',
                                'message': 'Internal server error: No audio data to process.'
                            })
                            self.log_request_info(status_code, time.time() - start_time)
                            return

                        # Generate job ID
                        job_id = str(uuid.uuid4())
                        
                        # Store job in Redis
                        pipe = redis_client.pipeline()
                        pipe.set(f"audio:job:{job_id}:input", processed_audio_data_b64)
                        pipe.set(f"audio:job:{job_id}:status", "queued")
                        pipe.set(f"audio:job:{job_id}:metadata", json.dumps({
                            'created_at': datetime.now().isoformat(),
                            'hostname': HOSTNAME,
                            'effects': data.get('effects', ['reverb', 'low_pass'])
                        }))
                        pipe.lpush("audio:queue", job_id)
                        pipe.expire(f"audio:job:{job_id}:input", 3600)  # 1 hour TTL
                        pipe.expire(f"audio:job:{job_id}:status", 3600)
                        pipe.expire(f"audio:job:{job_id}:metadata", 3600)
                        pipe.execute()
                        
                        logger.info(f"Created audio job {job_id}")
                        
                        status_code = self.send_json_response(200, {
                            'status': 'success',
                            'job_id': job_id,
                            'message': 'Audio job queued for processing',
                            'check_status_url': f'/audio/status/{job_id}',
                            'result_url': f'/audio/result/{job_id}'
                        })
                        
                    except Exception as e:
                        logger.error(f"Error creating audio job: {e}")
                        logger.error(traceback.format_exc())
                        status_code = self.send_json_response(500, {
                            'status': 'error',
                            'message': f'Failed to create job: {str(e)}'
                        })
            else:
                status_code = self.send_json_response(404, {'status': 'not found'})
                
        except json.JSONDecodeError:
            status_code = self.send_json_response(400, {
                'status': 'error',
                'message': 'Invalid JSON format'
            })

        self.log_request_info(status_code, time.time() - start_time)

    def do_PUT(self):
        start_time = time.time()
        if self.path == '/upload':
            self.handle_upload(start_time)
            return
        status_code = self.send_json_response(404, {'status': 'error', 'message': 'Not found'})
        self.log_request_info(status_code, time.time() - start_time)

    def handle_upload(self, start_time):
        """Drain an upload of arbitrary size and report exactly how much of it arrived."""
        declared_length = self.headers.get('Content-Length')
        transfer_encoding = self.headers.get('Transfer-Encoding', '') or 'none'
        expected_bytes = int(declared_length) if declared_length else None
        logger.info(f"[UPLOAD] start content_length={declared_length} transfer_encoding={transfer_encoding} "
                    f"content_type={self.headers.get('Content-Type', 'none')} peer={self.client_address[0]}")

        received_bytes = 0
        next_log_at = UPLOAD_LOG_INTERVAL_BYTES
        first_byte_seconds = None
        read_error = None
        try:
            for chunk in self.iter_request_body():
                if first_byte_seconds is None:
                    first_byte_seconds = time.time() - start_time
                    logger.info(f"[UPLOAD] first body byte after {first_byte_seconds * 1000:.0f}ms")
                received_bytes += len(chunk)
                if received_bytes >= next_log_at:
                    elapsed = time.time() - start_time
                    logger.info(f"[UPLOAD] {received_bytes / 1048576:.0f}MB received in {elapsed:.1f}s "
                                f"({received_bytes / 1048576 / elapsed:.1f}MB/s)")
                    next_log_at += UPLOAD_LOG_INTERVAL_BYTES
        except Exception as e:
            read_error = f"{type(e).__name__}: {e}"
            logger.error(f"[UPLOAD] body read failed after {received_bytes} bytes: {read_error}")

        duration = time.time() - start_time
        complete = read_error is None and (expected_bytes is None or received_bytes == expected_bytes)
        logger.info(f"[UPLOAD] done complete={complete} received={received_bytes} expected={expected_bytes} "
                    f"duration={duration:.1f}s")
        status_code = self.send_json_response(200 if complete else 400, {
            'status': 'success' if complete else 'incomplete',
            'received_bytes': received_bytes,
            'received_megabytes': round(received_bytes / 1048576, 2),
            'expected_bytes': expected_bytes,
            'transfer_encoding': transfer_encoding,
            'first_byte_seconds': round(first_byte_seconds, 3) if first_byte_seconds is not None else None,
            'duration_seconds': round(duration, 3),
            'throughput_megabytes_per_second': round(received_bytes / 1048576 / duration, 2) if duration > 0 else None,
            'read_error': read_error,
            'hostname': HOSTNAME
        })
        self.log_request_info(status_code, duration)

    def iter_request_body(self):
        """Yield the request body in chunks, handling both Content-Length and chunked transfer encoding."""
        if 'chunked' in self.headers.get('Transfer-Encoding', '').lower():
            while True:
                size_line = self.rfile.readline(MAX_CHUNK_HEADER_BYTES).split(b';', 1)[0].strip()
                if not size_line:
                    raise ConnectionError('connection closed before the chunk size line')
                chunk_size = int(size_line, 16)
                if chunk_size == 0:
                    while self.rfile.readline(MAX_CHUNK_HEADER_BYTES).strip():
                        pass
                    return
                remaining = chunk_size
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, UPLOAD_CHUNK_BYTES))
                    if not chunk:
                        raise ConnectionError(f'connection closed {remaining} bytes into a chunk')
                    remaining -= len(chunk)
                    yield chunk
                self.rfile.read(2)

        remaining = int(self.headers.get('Content-Length', 0))
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, UPLOAD_CHUNK_BYTES))
            if not chunk:
                raise ConnectionError(f'connection closed with {remaining} bytes of Content-Length outstanding')
            remaining -= len(chunk)
            yield chunk

    def _parse_form_body(self, raw_body, content_type):
        """Parse a urlencoded or multipart form body, preserving each field value's bytes exactly as received."""
        def describe(name, value_bytes):
            return {
                'name': name,
                'value_repr': repr(value_bytes.decode('utf-8', 'replace')),
                'byte_length': len(value_bytes),
                'contains_crlf': b'\r\n' in value_bytes,
                'contains_lf': b'\n' in value_bytes,
                'hex': value_bytes.hex(),
            }

        ctype = content_type.lower()
        if ctype.startswith('multipart/form-data'):
            boundary_match = re.search(r'boundary=([^;]+)', content_type)
            if not boundary_match:
                return []
            delimiter = b'--' + boundary_match.group(1).strip().strip('"').encode('latin-1')
            fields = []
            for segment in raw_body.split(delimiter):
                segment = segment[2:] if segment.startswith(b'\r\n') else segment
                header_blob, sep, value = segment.partition(b'\r\n\r\n')
                if not sep:
                    continue
                if value.endswith(b'\r\n'):
                    value = value[:-2]
                name_match = re.search(rb'name="([^"]*)"', header_blob)
                fields.append(describe(name_match.group(1).decode('latin-1') if name_match else None, value))
            return fields

        if ctype.startswith('application/x-www-form-urlencoded'):
            return [describe(name, value.encode('latin-1'))
                    for name, value in parse_qsl(raw_body.decode('latin-1'), keep_blank_values=True)]

        return []

class MetricsServer(HTTPServer):
    def __init__(self, metrics_collector, server_address, handler_class):
        self.metrics_collector = metrics_collector
        super().__init__(server_address, handler_class)

class MetricsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/api/metrics':
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            # Get metrics from the shared collector
            metrics = self.server.metrics_collector.get_metrics()
            self.wfile.write(metrics.encode('utf-8'))
        else:
            self.send_response(404)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'Not Found')

def handle_sigterm(signum, frame, server):
    """Handle SIGTERM signal"""
    print("\nReceived SIGTERM. Starting graceful shutdown...")
    
    # Mark server as shutting down
    SimpleHandler.start_shutdown()
    
    # Give ongoing requests time to complete (5 seconds)
    time.sleep(5)
    
    # Stop the server
    print("Stopping server...")
    server.shutdown()

def run_metrics_server(metrics_collector, port=9090):
    """Run the metrics server in a separate thread"""
    server = MetricsServer(
        metrics_collector,
        server_address=('', port),
        handler_class=MetricsHandler
    )
    logger.info(f"Metrics server running on port {port}")
    server.serve_forever()

def _peer_check_loop(peer_url, expected_tag, batch_size=10, period_seconds=30, timeout_seconds=2.0):
    url = f"{peer_url.rstrip('/')}/porter-image-tag"
    logger.info(f"[PEER-CHECK] starting; peer_url={url} expected_tag={expected_tag}")
    while True:
        for _ in range(batch_size):
            try:
                req = urllib.request.Request(url)
                req.add_header('User-Agent', 'porter-peer-check')
                with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                    status = getattr(resp, 'status', None) or resp.getcode()
                    body = resp.read().decode('utf-8', errors='replace')
                try:
                    data = json.loads(body)
                    got_tag = data.get('porter_image_tag', '')
                    peer_host = data.get('hostname', '')
                except Exception:
                    got_tag = None
                    peer_host = ''
                if got_tag is None:
                    logger.error(f"[PEER-CHECK ERROR] expected={expected_tag} url={url} status={status} parse_error=invalid_json body_snippet={body[:200]}")
                elif str(got_tag) == str(expected_tag):
                    logger.info(f"[PEER-CHECK] match expected={expected_tag} got={got_tag} peer_host={peer_host} url={url} status={status}")
                else:
                    logger.error(f"[PEER-CHECK MISMATCH] expected={expected_tag} got={got_tag} peer_host={peer_host} url={url} status={status}")
            except Exception as e:
                logger.error(f"[PEER-CHECK ERROR] expected={expected_tag} url={url} error={e}")
            time.sleep(0.2)
        time.sleep(period_seconds)

def run(server_class=ThreadingHTTPServer, handler_class=SimpleHandler, port=3000, startup_delay=10):
    # Get startup_delay from environment if available
    startup_delay = int(os.environ.get('STARTUP_DELAY_SECONDS', startup_delay))
    # Optional: pre-bind init block to simulate full unavailability before ports are listening
    init_block_seconds = int(os.environ.get('INIT_BLOCK_SECONDS', '20'))
    
    # Read configuration from environment variables
    handler_class.error_rate_percent = float(os.environ.get('ERROR_RATE_PERCENT', '0'))
    handler_class.latency_injection_ms = float(os.environ.get('LATENCY_INJECTION_MS', '0'))
    handler_class.trace_propagation = os.environ.get('TRACE_PROPAGATION', 'true').lower() == 'true'
    if os.environ.get('HTTP_KEEPALIVE', 'false').lower() == 'true':
        handler_class.protocol_version = 'HTTP/1.1'

    # If an init block is defined, perform it before starting any servers
    if init_block_seconds > 0:
        logger.info(f"Init block enabled: sleeping {init_block_seconds} seconds before starting servers")
        time.sleep(init_block_seconds)

    # Start preparation in a separate thread
    prep_thread = threading.Thread(
        target=handler_class.prepare_server,
        args=(startup_delay,),
        daemon=True
    )
    prep_thread.start()

    # Start the metrics server in a separate thread
    metrics_thread = threading.Thread(
        target=run_metrics_server,
        args=(handler_class.metrics,),
        daemon=True
    )
    metrics_thread.start()

    # Start the peer image-tag checker if configured
    peer_url = os.environ.get('PORTER_PEER_APP_URL', '').strip()
    expected_tag = os.environ.get('PORTER_IMAGE_TAG', '')
    if peer_url:
        peer_thread = threading.Thread(
            target=_peer_check_loop,
            args=(peer_url, expected_tag),
            daemon=True
        )
        peer_thread.start()

    # Start the main server
    server_address = ('', port)
    httpd = server_class(server_address, handler_class)
    logger.info(f"Main server running on port {port}")
    logger.info(f"Server configuration: error_rate={handler_class.error_rate_percent}%, latency={handler_class.latency_injection_ms}ms, tracing={handler_class.trace_propagation}")

    # Set up SIGTERM handler
    signal.signal(signal.SIGTERM, lambda signum, frame: handle_sigterm(signum, frame, httpd))

    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()

if __name__ == '__main__':
    run(
        port=int(os.environ.get('PORT', 3000)),
        startup_delay=int(os.environ.get('STARTUP_DELAY_SECONDS', 10))
    )
