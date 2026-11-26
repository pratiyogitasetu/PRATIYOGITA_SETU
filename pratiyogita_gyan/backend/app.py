#!/usr/bin/env python3
"""
Updated Flask Backend for React Frontend
Flask API providing backend services for the React chat interface
Connected to Pinecone PYQ index
"""

import sys
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

from flask import Flask, request, jsonify
from flask_cors import CORS
import os
import json
import time
import hashlib
import re
import glob
from groq import Groq
from pinecone import Pinecone
# Optional ML dependencies for local embeddings (loaded dynamically if installed)
SentenceTransformer = None
try:
    SentenceTransformer = getattr(__import__("sentence_transformers", fromlist=["SentenceTransformer"]), "SentenceTransformer", None)
except Exception:
    SentenceTransformer = None

TextEmbedding = None
try:
    TextEmbedding = getattr(__import__("fastembed", fromlist=["TextEmbedding"]), "TextEmbedding", None)
except Exception:
    TextEmbedding = None

import httpx

InferenceClient = None
try:
    InferenceClient = getattr(__import__("huggingface_hub", fromlist=["InferenceClient"]), "InferenceClient", None)
except Exception:
    InferenceClient = None
try:
    from openai import OpenAI
except Exception:
    OpenAI = None
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid
from functools import wraps
import traceback

# Constrain native library threading for low-RAM free tiers (Render, etc.)
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")
os.environ.setdefault("FASTEMBED_CACHE_PATH", "/tmp/fastembed_cache")

# Debug mode control (set DEBUG_MODE=1 in .env to enable verbose logging)
DEBUG_MODE = os.getenv('DEBUG_MODE', '0').lower() in {'1', 'true', 'yes'}

# Cache configuration to prevent memory leaks
MAX_CACHE_SIZE = int(os.getenv('MAX_CACHE_SIZE', '100'))  # Maximum number of cached items
CACHE_CLEANUP_INTERVAL = int(os.getenv('CACHE_CLEANUP_INTERVAL', '300'))  # Clean expired entries every 5 minutes

# Rate limiting configuration (adjust based on your Heroku plan)
RATE_LIMIT_MAX_REQUESTS = int(os.getenv('RATE_LIMIT_MAX_REQUESTS', '20'))  # Max requests per window
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv('RATE_LIMIT_WINDOW_SECONDS', '60'))  # Time window in seconds

# Optional dotenv - for local development only
try:
    from dotenv import load_dotenv
    _backend_env = os.path.join(os.path.dirname(__file__), '.env')
    _root_env = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env')
    if os.path.exists(_backend_env):
        load_dotenv(_backend_env, override=True)
    elif os.path.exists(_root_env):
        load_dotenv(_root_env, override=True)
    else:
        load_dotenv()
except ImportError:
    pass  # On production, env vars are set directly

app = Flask(__name__)

# Request size limit to prevent memory issues (1MB)
app.config['MAX_CONTENT_LENGTH'] = 1 * 1024 * 1024

# Production-ready CORS configuration
# Get allowed origins from environment variable or use defaults
ALLOWED_ORIGINS_RAW = os.getenv('ALLOWED_ORIGINS', 'http://localhost:5173,http://localhost:3000,http://localhost:3001,http://localhost:3002')
ALLOWED_ORIGINS = ALLOWED_ORIGINS_RAW.split(',')

# Validate ALLOWED_ORIGINS in production
if os.getenv('FLASK_ENV') == 'production':
    if not os.getenv('ALLOWED_ORIGINS'):
        raise RuntimeError('ALLOWED_ORIGINS environment variable must be set in production')
    # Validate all origins use HTTPS in production
    for origin in ALLOWED_ORIGINS:
        origin = origin.strip()
        if origin and not origin.startswith('https://'):
            raise RuntimeError(f'Production origin must use HTTPS: {origin}')

# Add production frontend URL if in production
if os.getenv('FLASK_ENV') == 'production':
    # User should set ALLOWED_ORIGINS env var with their Vercel URL
    # Example: ALLOWED_ORIGINS=https://your-app.vercel.app,https://your-app-preview.vercel.app
    pass

CORS(app, 
     origins=ALLOWED_ORIGINS,
     methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
     allow_headers=["Content-Type", "Authorization", "Access-Control-Allow-Origin"],
     supports_credentials=True)

# Configure production logging
import logging
if os.getenv('FLASK_ENV') == 'production':
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s'
    )
    app.logger.setLevel(logging.INFO)
else:
    logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
    )
    app.logger.setLevel(logging.DEBUG)

# Silence noisy HTTP client debug logs unless explicitly needed
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# Global variables to store initialized components
search_components = {}
system_initialized = False
rate_limit_storage = {}
rate_limit_lock = threading.Lock()
_init_lock = threading.Lock()

# Simple in-memory cache for expensive read-only operations
_cache_store = {}
_cache_lock = threading.Lock()
_last_cleanup = time.time()

def _cleanup_cache():
    """Remove expired entries to prevent memory leaks."""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < CACHE_CLEANUP_INTERVAL:
        return
    
    with _cache_lock:
        expired_keys = [k for k, (_, exp) in _cache_store.items() if exp and now > exp]
        for k in expired_keys:
            _cache_store.pop(k, None)
        _last_cleanup = now
        
        # Enforce max cache size using LRU (remove oldest if over limit)
        if len(_cache_store) > MAX_CACHE_SIZE:
            # Simple LRU: remove 20% of oldest entries
            items_with_time = [(k, v[1] or 0) for k, v in _cache_store.items()]
            items_with_time.sort(key=lambda x: x[1])
            to_remove = items_with_time[:int(MAX_CACHE_SIZE * 0.2)]
            for k, _ in to_remove:
                _cache_store.pop(k, None)

def _get_cached_value(key):
    now = time.time()
    _cleanup_cache()  # Periodic cleanup
    with _cache_lock:
        entry = _cache_store.get(key)
        if not entry:
            return None
        value, expires_at = entry
        if expires_at and now > expires_at:
            _cache_store.pop(key, None)
            return None
        return value

def _set_cached_value(key, value, ttl_seconds=None):
    expires_at = time.time() + ttl_seconds if ttl_seconds else None
    with _cache_lock:
        _cache_store[key] = (value, expires_at)

def _get_index_stats_cached(index, cache_key, ttl_seconds=60):
    cached = _get_cached_value(cache_key)
    if cached is not None:
        return cached
    stats = index.describe_index_stats()
    _set_cached_value(cache_key, stats, ttl_seconds)
    return stats


def safe_int(value, default, min_value=None, max_value=None):
    """Safely parse int with optional clamp bounds."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = int(default)

    if min_value is not None:
        parsed = max(min_value, parsed)
    if max_value is not None:
        parsed = min(max_value, parsed)
    return parsed


def safe_float(value, default, min_value=None, max_value=None):
    """Safely parse float with optional clamp bounds."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = float(default)

    if min_value is not None:
        parsed = max(min_value, parsed)
    if max_value is not None:
        parsed = min(max_value, parsed)
    return parsed

def rate_limit(max_requests=None, window_seconds=None):
    """Simple rate limiting decorator
    
    Args:
        max_requests: Maximum requests allowed (defaults to RATE_LIMIT_MAX_REQUESTS env)
        window_seconds: Time window in seconds (defaults to RATE_LIMIT_WINDOW_SECONDS env)
    """
    if max_requests is None:
        max_requests = RATE_LIMIT_MAX_REQUESTS
    if window_seconds is None:
        window_seconds = RATE_LIMIT_WINDOW_SECONDS
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            client_ip = request.remote_addr
            current_time = time.time()

            with rate_limit_lock:
                # Periodic cleanup of stale IP buckets to prevent unbounded growth
                stale_ips = []
                for ip, timestamps in rate_limit_storage.items():
                    recent = [ts for ts in timestamps if current_time - ts < window_seconds]
                    if recent:
                        rate_limit_storage[ip] = recent
                    else:
                        stale_ips.append(ip)
                for ip in stale_ips:
                    rate_limit_storage.pop(ip, None)

                bucket = rate_limit_storage.setdefault(client_ip, [])

                # Check rate limit
                if len(bucket) >= max_requests:
                    return jsonify({
                        'error': 'Rate limit exceeded',
                        'message': f'Maximum {max_requests} requests per {window_seconds} seconds'
                    }), 429

                # Add current request
                bucket.append(current_time)
            
            return f(*args, **kwargs)
        return decorated_function
    return decorator

@app.after_request
def after_request(response):
    """Add security headers to all responses"""
    # Note: CORS is handled by Flask-CORS, not here
    # Adding wildcard here would override Flask-CORS security settings
    response.headers.add('X-Content-Type-Options', 'nosniff')
    response.headers.add('X-Frame-Options', 'DENY')
    response.headers.add('X-XSS-Protection', '1; mode=block')
    return response

@app.errorhandler(404)
def not_found(error):
    return jsonify({'error': 'Endpoint not found'}), 404


@app.errorhandler(413)
def payload_too_large(error):
    return jsonify({
        'error': 'Payload too large',
        'message': 'Request body exceeds 1MB limit'
    }), 413

@app.errorhandler(500)
def internal_error(error):
    return jsonify({
        'error': 'Internal server error',
        'message': 'An unexpected error occurred'
    }), 500

@app.errorhandler(Exception)
def handle_exception(e):
    app.logger.error(f'Unhandled exception: {str(e)}')
    app.logger.error(traceback.format_exc())
    
    # In production, don't expose internal error details
    is_production = os.getenv('FLASK_ENV') == 'production'
    
    return jsonify({
        'error': 'An unexpected error occurred',
        'message': 'Please try again later' if is_production else str(e),
        'type': type(e).__name__ if not is_production else None
    }), 500

def load_api_keys():
    """Load API keys from environment variables"""
    openai_api_key = os.getenv('OPENAI_API_KEY')
    groq_api_key = os.getenv('GROQ_API_KEY')
    pine_api_key = os.getenv('PINECONE_API_KEY')
    
    is_production = os.getenv('FLASK_ENV') == 'production'

    if not openai_api_key:
        if is_production:
            app.logger.warning("⚠️ OPENAI_API_KEY not found. Primary LLM routing will be unavailable.")
        elif DEBUG_MODE:
            print("\n⚠️ OPENAI_API_KEY not found. Primary LLM routing will be unavailable.\n")

    if not groq_api_key:
        if is_production:
            app.logger.warning("⚠️ GROQ_API_KEY not found. Groq fallback will be unavailable.")
        elif DEBUG_MODE:
            print("\n⚠️ GROQ_API_KEY not found. Groq fallback will be unavailable.\n")
    
    if not pine_api_key:
        if is_production:
            app.logger.error("❌ CRITICAL: PINECONE_API_KEY not found in environment variables!")
        elif DEBUG_MODE:
            print("\n❌ CRITICAL: PINECONE_API_KEY not found in environment variables!")
            print("   Please create a .env file with your API keys or set them in your environment.")
            print("   Example: PINECONE_API_KEY=your_key_here\n")

    return openai_api_key, groq_api_key, pine_api_key

try:
    torch = __import__("torch")
except Exception:
    torch = None
import inspect
from typing import Any, Dict

# Reduce CPU thread usage to lower memory/CPU pressure on small instances
if torch is not None:
    torch.set_num_threads(1)
    try:
        torch.set_num_interop_threads(1)
    except Exception:
        pass
    torch.set_grad_enabled(False)

def create_sentence_transformer(model_name: str, device: str = "cpu"):
    """Create SentenceTransformer with backward-compatible kwargs."""
    if SentenceTransformer is None:
        raise RuntimeError("sentence-transformers is not installed.")
    kwargs: Dict[str, Any] = {"device": device}
    try:
        sig = inspect.signature(SentenceTransformer.__init__)
        if "model_kwargs" in sig.parameters:
            kwargs["model_kwargs"] = {"torch_dtype": torch.float32}
    except Exception:
        pass
    return SentenceTransformer(model_name, **kwargs)  # type: ignore[call-arg]

def create_embedding_model():
    """Create embedding model aligned with RAG defaults (NVIDIA Nemotron or BGE-base, 768d)."""
    provider = os.getenv("EMBEDDING_PROVIDER", "nvidia").strip().lower()
    local_model = os.getenv("LOCAL_EMBEDDING_MODEL", "BAAI/bge-base-en-v1.5")
    embedding_device = os.getenv("EMBEDDING_DEVICE", "cpu")
    nvidia_key = os.getenv("NVIDIA_API_KEY", "").strip()
    nvidia_model = os.getenv("NVIDIA_EMBED_MODEL", "nvidia/nemotron-3.5-embed-1b")
    nvidia_dim = int(os.getenv("NVIDIA_EMBED_DIMENSION", "768"))

    # Primary: NVIDIA Nemotron API (preferred)
    if nvidia_key and nvidia_key != "your-nvidia-api-key-here":
        try:
            client = NvidiaEmbeddingClient(nvidia_key, nvidia_model, target_dim=nvidia_dim)
            return client, f"nvidia-nemotron-{nvidia_dim}d"
        except Exception as e:
            app.logger.warning(f"⚠️  NVIDIA Nemotron init failed in RAG: {e}")

    if provider == "local" and SentenceTransformer is not None:
        try:
            return create_sentence_transformer(local_model, device=embedding_device), "sentence-transformers-local"
        except Exception as e:
            app.logger.warning(f"⚠️  Local embedding model failed: {e}")

    use_hf = os.getenv("USE_HF_EMBEDDINGS", "0").lower() in {"1", "true", "yes"}
    if use_hf:
        hf_token = os.getenv("HF_API_KEY")
        hf_model = os.getenv("HF_EMBEDDING_MODEL", local_model)
        if not hf_token:
            raise RuntimeError("HF_API_KEY is required when USE_HF_EMBEDDINGS=1")
        return HFEmbeddingClient(hf_token, hf_model), "huggingface"

    use_fastembed = os.getenv("USE_FASTEMBED", "0").lower() in {"1", "true", "yes"}
    if use_fastembed and TextEmbedding is not None:
        model_name = os.getenv("FASTEMBED_MODEL", "BAAI/bge-base-en-v1.5")
        cache_path = os.getenv("FASTEMBED_CACHE_PATH", "/tmp/fastembed_cache")
        try:
            os.makedirs(cache_path, exist_ok=True)
            os.environ["FASTEMBED_CACHE_PATH"] = cache_path
            return TextEmbedding(model_name), "fastembed"
        except Exception as e:
            app.logger.warning(f"⚠️  Fastembed failed: {e}")

    # Fallback to local sentence-transformers only if installed
    if SentenceTransformer is not None:
        return create_sentence_transformer("BAAI/bge-base-en-v1.5", device=embedding_device), "sentence-transformers"

    raise RuntimeError("NVIDIA_API_KEY is not set or empty in backend/.env. Please add your NVIDIA API key.")


def create_mcq_embedding_model():
    """Create MCQ embedding model.
    Prioritizes NVIDIA API (768d Nemotron) without requiring local PyTorch/sentence-transformers.
    """
    provider = os.getenv("MCQ_EMBEDDING_PROVIDER", os.getenv("EMBEDDING_PROVIDER", "nvidia")).strip().lower()
    local_model = os.getenv("MCQ_EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    embedding_device = os.getenv("MCQ_EMBEDDING_DEVICE", os.getenv("EMBEDDING_DEVICE", "cpu"))
    nvidia_key = os.getenv("NVIDIA_API_KEY", "").strip()
    nvidia_model = os.getenv("NVIDIA_EMBED_MODEL", "nvidia/nemotron-3.5-embed-1b")
    nvidia_dim = int(os.getenv("NVIDIA_EMBED_DIMENSION", "768"))

    # Primary: NVIDIA Nemotron-3-Embed-1B
    if nvidia_key and nvidia_key != "your-nvidia-api-key-here":
        try:
            client = NvidiaEmbeddingClient(nvidia_key, nvidia_model, target_dim=nvidia_dim)
            return client, f"nvidia-nemotron-{nvidia_dim}d"
        except Exception as e:
            app.logger.warning(f"⚠️  NVIDIA Nemotron MCQ init failed: {e}")

    # HuggingFace Inference API
    use_hf = os.getenv("USE_HF_EMBEDDINGS", "0").lower() in {"1", "true", "yes"}
    if use_hf:
        hf_token = os.getenv("HF_API_KEY")
        hf_model = os.getenv("HF_MCQ_EMBEDDING_MODEL", local_model)
        if not hf_token:
            raise RuntimeError("HF_API_KEY is required when USE_HF_EMBEDDINGS=1")
        return HFEmbeddingClient(hf_token, hf_model), "huggingface-mcq"

    # FastEmbed
    use_fastembed = os.getenv("USE_FASTEMBED_FOR_MCQ", os.getenv("USE_FASTEMBED", "0")).lower() in {"1", "true", "yes"}
    if use_fastembed and TextEmbedding is not None:
        model_name = os.getenv("FASTEMBED_MCQ_MODEL", local_model)
        cache_path = os.getenv("FASTEMBED_CACHE_PATH", "/tmp/fastembed_cache")
        try:
            os.makedirs(cache_path, exist_ok=True)
            os.environ["FASTEMBED_CACHE_PATH"] = cache_path
            return TextEmbedding(model_name), "fastembed-mcq"
        except Exception as e:
            app.logger.warning(f"⚠️  Fastembed MCQ model failed: {e}")

    # Fallback to local sentence-transformers only if installed
    if SentenceTransformer is not None:
        try:
            return create_sentence_transformer("BAAI/bge-base-en-v1.5", device=embedding_device), "sentence-transformers-local-mcq"
        except Exception as e:
            app.logger.warning(f"⚠️  Local MCQ embedding model failed: {e}")
        return create_sentence_transformer("BAAI/bge-small-en-v1.5", device=embedding_device), "sentence-transformers-mcq"

    raise RuntimeError("NVIDIA_API_KEY is not set or empty in backend/.env. Please add your NVIDIA API key.")


class HFEmbeddingClient:
    """Hugging Face Inference API client for embeddings (feature-extraction)."""
    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model
        if InferenceClient is None:
            raise RuntimeError("huggingface_hub is required for HF embeddings")
        self.client = InferenceClient(api_key=self.api_key)

    def _fallback_feature_extraction(self, inputs):
        url = f"https://api-inference.huggingface.co/pipeline/feature-extraction/{self.model}"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {"inputs": inputs}
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            return resp.json()

    def embed(self, texts):
        inputs = texts[0] if isinstance(texts, list) and len(texts) == 1 else texts
        last_error = None
        for attempt in range(3):
            try:
                # huggingface_hub API differs by version; prefer positional input
                data = self.client.feature_extraction(
                    inputs,
                    model=self.model,
                )
                break
            except TypeError:
                # Older/newer versions may require keyword-only input
                data = self.client.feature_extraction(
                    text=inputs,
                    model=self.model,
                )
                break
            except Exception as e:
                last_error = e
                time.sleep(0.6 * (attempt + 1))
        else:
            raise RuntimeError(f"HF embeddings failed after retries: {last_error}")

        if hasattr(data, "tolist"):
            data = data.tolist()

        def _has_data(obj):
            if obj is None:
                return False
            if hasattr(obj, "size"):
                return obj.size > 0
            try:
                return len(obj) > 0
            except Exception:
                return True

        if not _has_data(data):
            try:
                data = self._fallback_feature_extraction(inputs)
            except Exception as e:
                raise RuntimeError(f"HF embeddings returned empty vectors: {e}")

        # HF returns token embeddings; mean-pool to sentence embeddings
        def mean_pool(token_matrix):
            if token_matrix is None:
                return []
            if hasattr(token_matrix, "tolist"):
                token_matrix = token_matrix.tolist()
            if not token_matrix:
                return []
            dims = len(token_matrix[0])
            pooled = [0.0] * dims
            for token_vec in token_matrix:
                for i, v in enumerate(token_vec):
                    pooled[i] += float(v)
            count = float(len(token_matrix))
            return [v / count for v in pooled]

        if isinstance(data, list) and data and isinstance(data[0], list) and data and isinstance(data[0][0], list):
            return [mean_pool(item) for item in data]
        if isinstance(data, list) and data and isinstance(data[0], list):
            return [mean_pool(data)]
        if isinstance(data, list) and data and isinstance(data[0], (float, int)):
            return [list(map(float, data))]
        return []

import math

class NvidiaEmbeddingClient:
    """NVIDIA NIM API client for Nemotron-3-Embed-1B embeddings.

    Calls the OpenAI-compatible endpoint at integrate.api.nvidia.com,
    then slices the 2048-d output to *target_dim* and L2-normalizes.
    """

    API_URL = "https://integrate.api.nvidia.com/v1/embeddings"
    MAX_RETRIES = 4
    NVIDIA_FALLBACK_MODELS = [
        "nvidia/nemotron-3.5-embed-1b",
        "nvidia/llama-3.2-nv-embedqa-1b-v2",
        "nvidia/llama-3.2-nemoretriever-300m-embed-v2",
        "baai/bge-m3"
    ]

    def __init__(self, api_key: str, model: str = "nvidia/nemotron-3.5-embed-1b",
                 target_dim: int = 768):
        self.api_key = api_key
        self.model = model
        self.target_dim = target_dim  # 512, 768, 1024, or 2048

    # ---- internal helpers ------------------------------------------------

    @staticmethod
    def _l2_normalize(vec):
        """L2-normalize a list of floats in pure Python."""
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return vec
        return [v / norm for v in vec]

    def _slice_and_normalize(self, full_vec):
        """Slice full 2048-d vector to target_dim and re-normalize."""
        sliced = full_vec[:self.target_dim]
        return self._l2_normalize(sliced)

    # ---- public API ------------------------------------------------------

    def embed(self, texts, input_type="query"):
        """Embed a list of texts.

        Args:
            texts: list of strings to embed.
            input_type: 'query' for search queries, 'passage' for document
                        indexing.  Nemotron uses this to optimise retrieval.

        Returns:
            list of float-lists, each of length *target_dim*.
        """
        if isinstance(texts, str):
            texts = [texts]

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        current_model = self.model
        payload = {
            "input": texts,
            "model": current_model,
            "input_type": input_type,
        }

        last_error = None
        for attempt in range(self.MAX_RETRIES):
            try:
                with httpx.Client(timeout=30.0) as client:
                    resp = client.post(self.API_URL, headers=headers, json=payload)
                    resp.raise_for_status()
                    data = resp.json()

                # OpenAI-compatible response: data.data[i].embedding
                embeddings = [item["embedding"] for item in data["data"]]

                # Slice to target dimension and re-normalize
                if self.target_dim < 2048:
                    embeddings = [self._slice_and_normalize(vec) for vec in embeddings]
                else:
                    # Full 2048-d – still ensure float list
                    embeddings = [list(map(float, vec)) for vec in embeddings]

                return embeddings

            except httpx.HTTPStatusError as e:
                last_error = e
                if e.response.status_code == 429:
                    # Rate limited – back off
                    wait = 2.0 * (attempt + 1)
                    app.logger.warning(f"⚠️  NVIDIA API rate limited (429). Retrying in {wait}s...")
                    time.sleep(wait)
                elif e.response.status_code in (404, 410):
                    # Model retired or unavailable – try fallback model
                    candidate_pool = [m for m in self.NVIDIA_FALLBACK_MODELS if m != payload["model"]]
                    if candidate_pool:
                        next_model = candidate_pool[0]
                        app.logger.warning(
                            f"⚠️  NVIDIA model '{payload['model']}' returned {e.response.status_code}. "
                            f"Retrying with fallback '{next_model}'..."
                        )
                        self.model = next_model
                        payload["model"] = next_model
                        continue
                    else:
                        raise
                elif e.response.status_code >= 500:
                    time.sleep(1.0 * (attempt + 1))
                else:
                    raise
            except Exception as e:
                last_error = e
                time.sleep(1.0 * (attempt + 1))

        raise RuntimeError(f"NVIDIA embedding API failed after {self.MAX_RETRIES} retries: {last_error}")


def encode_texts(model, texts):
    """Encode texts to list of float vectors for either backend."""
    ttl_seconds = int(os.getenv("EMBEDDING_CACHE_TTL", "600"))
    cached_vectors = {}
    missing = []

    for text in texts:
        cache_key = f"embed:{hashlib.sha256(text.encode()).hexdigest()}"
        cached = _get_cached_value(cache_key)
        if cached is not None:
            cached_vectors[text] = cached
        else:
            missing.append((text, cache_key))

    if missing:
        to_encode = [text for text, _ in missing]

        def _normalize_vectors(raw_vectors):
            if raw_vectors is None:
                return []
            # If a single vector came back for a single input
            if isinstance(raw_vectors, list) and raw_vectors and isinstance(raw_vectors[0], (float, int)):
                return [list(map(float, raw_vectors))]
            normalized = []
            for vec in raw_vectors:
                if hasattr(vec, "tolist"):
                    normalized.append(vec.tolist())
                elif isinstance(vec, list):
                    normalized.append(list(map(float, vec)))
            return normalized

        if hasattr(model, "embed"):
            raw_vectors = model.embed(to_encode)
            new_vectors = _normalize_vectors(raw_vectors)
        else:
            try:
                encoded = model.encode(
                    to_encode,
                    normalize_embeddings=True,
                    show_progress_bar=False
                )
            except TypeError:
                encoded = model.encode(to_encode)
            new_vectors = _normalize_vectors(encoded)

        if not new_vectors or len(new_vectors) != len(to_encode):
            raise RuntimeError("Embedding backend returned no vectors")

        for (text, cache_key), vector in zip(missing, new_vectors):
            _set_cached_value(cache_key, vector, ttl_seconds)
            cached_vectors[text] = vector

    try:
        return [cached_vectors[text] for text in texts]
    except KeyError as e:
        raise RuntimeError(f"Missing embedding for text: {e}")

def encode_query(model, text: str):
    return encode_texts(model, [text])[0]


def _match_dimension_error(message: str):
    """Extract (query_dim, index_dim) from Pinecone dimension mismatch message."""
    if not message:
        return None, None
    match = re.search(
        r"Vector dimension\s*(\d+)\s*does not match the dimension of the index\s*(\d+)",
        message,
        re.IGNORECASE,
    )
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _resize_vector(vector, target_dim: int):
    """Resize embedding vector to target dimension by trim/pad."""
    if target_dim <= 0:
        return vector
    if len(vector) == target_dim:
        return vector
    if len(vector) > target_dim:
        return vector[:target_dim]
    return vector + [0.0] * (target_dim - len(vector))


def safe_pinecone_query(index, vector, **kwargs):
    """Query Pinecone and retry once with adjusted vector if dimensions mismatch."""
    try:
        return index.query(vector=vector, **kwargs)
    except Exception as e:
        query_dim, index_dim = _match_dimension_error(str(e))
        if not index_dim:
            raise

        adjusted_vector = _resize_vector(vector, index_dim)
        app.logger.warning(
            f"Pinecone dimension mismatch detected (query={query_dim}, index={index_dim}). Retrying with adjusted vector."
        )
        return index.query(vector=adjusted_vector, **kwargs)


def _extract_index_dimension(stats):
    """Get Pinecone index dimension from stats object/dict."""
    if stats is None:
        return None
    if isinstance(stats, dict):
        dim = stats.get("dimension")
        return int(dim) if dim is not None else None
    dim = getattr(stats, "dimension", None)
    if dim is not None:
        return int(dim)
    to_dict = getattr(stats, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, dict) and data.get("dimension") is not None:
            return int(data.get("dimension"))
    return None


def encode_mcq_query(text: str):
    """Encode MCQ query using the shared embedding model."""
    mcq_model = search_components.get('mcq_model')
    if mcq_model is None:
        raise RuntimeError("MCQ model not initialized")
    return encode_query(mcq_model, text)


INDEX_NAMESPACE_MAP = {
    "pyq1": ["DEFENCE_EXAMS", "CIVIL_SERVICES_EXAMS", "POLICE_EXAMS"],
    "pyq2": ["SSC_EXAMS", "RAILWAY_EXAMS", "BANKING_EXAMS"],
    "pyq3": ["MBA_EXAMS", "CUET_AND_UG_ENTRANCE_EXAMS", "PG_EXAMS"],
    "pyq4": ["ENGINEERING_RECRUITING_EXAMS", "TEACHING_EXAMS", "JUDICIARY_EXAMS"]
}

def get_all_mcq_index_namespace_pairs():
    """Retrieve all (index_name, index_obj, namespace) tuples across all active Pinecone pyq indexes."""
    mcq_indexes = search_components.get('mcq_indexes', {})
    if not mcq_indexes:
        single = search_components.get('mcq_index')
        if single:
            mcq_indexes = {'pyq1': single}
        else:
            return []
    
    pairs = []
    for idx_name, idx_obj in mcq_indexes.items():
        try:
            stats = _get_index_stats_cached(idx_obj, f'mcq_stats_{idx_name}', ttl_seconds=60)
            ns_list = list(stats.namespaces.keys()) if stats and hasattr(stats, 'namespaces') and stats.namespaces else []
            if not ns_list:
                ns_list = INDEX_NAMESPACE_MAP.get(idx_name, [])
            for ns in ns_list:
                pairs.append((idx_name, idx_obj, ns))
        except Exception as e:
            app.logger.warning(f"Error fetching stats for {idx_name}: {e}")
            for ns in INDEX_NAMESPACE_MAP.get(idx_name, []):
                pairs.append((idx_name, idx_obj, ns))
    return pairs

def get_all_mcq_total_vectors():
    """Retrieve cached or parallel-computed total vector count across all 4 pyq indexes."""
    cached = _get_cached_value('all_mcq_total_vectors')
    if cached is not None:
        return cached
    
    mcq_indexes = search_components.get('mcq_indexes', {})
    if not mcq_indexes and search_components.get('mcq_index'):
        mcq_indexes = {'pyq1': search_components.get('mcq_index')}
    
    if not mcq_indexes:
        return 4190
    
    def _fetch_one(item):
        idx_name, idx_obj = item
        try:
            st = _get_index_stats_cached(idx_obj, f'mcq_stats_{idx_name}', ttl_seconds=60)
            cnt = getattr(st, 'total_vector_count', None)
            if cnt is None and isinstance(st, dict):
                cnt = st.get('total_vector_count', 0)
            return cnt or 0
        except Exception:
            return 0

    with ThreadPoolExecutor(max_workers=max(1, len(mcq_indexes))) as executor:
        counts = list(executor.map(_fetch_one, mcq_indexes.items()))
        total = sum(counts)
    
    if total <= 0:
        total = 4190
    _set_cached_value('all_mcq_total_vectors', total, ttl_seconds=60)
    return total


EDU_NAMESPACES = ["ECONOMICS", "GEOGRAPHY", "HISTORY", "POLITY"]
CLASS_OPTIONS = [
    {"value": "class-6", "label": "Class 6"},
    {"value": "class-7", "label": "Class 7"},
    {"value": "class-8", "label": "Class 8"},
    {"value": "class-9", "label": "Class 9"},
    {"value": "class-10", "label": "Class 10"},
    {"value": "class-11", "label": "Class 11"},
    {"value": "class-12", "label": "Class 12"},
]

ANSWER_LENGTH_PROFILES = {
    "very_short": {
        "label": "Very Short",
        "max_tokens": 340,
        "context_chars": 4500,
        "min_words": 75,
        "max_words": 135,
        "instruction": (
            "Provide a concise, student-friendly answer in 4-5 clear bullet points. "
            "Each bullet must be one complete sentence with exam-relevant facts. "
            "Keep language simple and high-yield for revision. "
            "No filler words. End with one short takeaway sentence."
        ),
        "format_hint": "4-5 bullets + one takeaway line"
    },
    "short": {
        "label": "Short",
        "max_tokens": 620,
        "context_chars": 9000,
        "min_words": 160,
        "max_words": 250,
        "instruction": (
            "Start with a 2-sentence overview in simple language. "
            "Then provide 5-6 detailed bullet points that a student can revise from quickly. "
            "Include key facts, terms, and one practical/example-based point where relevant. "
            "End with a 1-line exam takeaway."
        ),
        "format_hint": "2-line intro + 5-6 bullets + 1-line takeaway"
    },
    "normal": {
        "label": "Normal",
        "max_tokens": 1100,
        "context_chars": 12000,
        "min_words": 320,
        "max_words": 620,
        "instruction": (
            "Provide a well-structured, student-first explanation: "
            "1) Start with a clear 3-4 sentence introduction defining the topic and why it matters. "
            "2) Present 6-8 detailed bullet points covering core concepts, causes/effects, or features as relevant. "
            "3) Add one short example or context clue in at least 2 bullets when useful. "
            "4) End with a 'Key Takeaways' section of 2 concise lines for revision."
        ),
        "format_hint": "3-4 sentence intro + 6-8 bullets + Key Takeaways (2 lines)"
    },
    "explanatory": {
        "label": "Explanatory (Comprehensive)",
        "max_tokens": 2300,
        "context_chars": 19000,
        "min_words": 700,
        "max_words": 1700,
        "instruction": (
            "Provide a comprehensive, exam-oriented explanation in depth. "
            "Start with a clear 4-5 sentence introduction defining the topic, scope, and importance. "
            "Then explain major aspects in 10-14 detailed bullets, including definitions, mechanisms, chronology, and implications where relevant. "
            "Use concrete examples, dates, and factual anchors from context whenever available. "
            "Conclude with a brief 'Summary for Revision' section (3 lines) and an 'Exam Tip' line."
        ),
        "format_hint": "4-5 sentence intro + 10-14 detailed bullets + Summary for Revision (3 lines) + Exam Tip"
    },
}

_SENTENCE_END_RE = re.compile(r"([.!?])\s+")

def _trim_to_sentence_boundary(text: str) -> str:
    if not text:
        return text
    # Find last sentence-ending punctuation and trim after it
    matches = list(_SENTENCE_END_RE.finditer(text))
    if matches:
        end_idx = matches[-1].end()
        return text[:end_idx].strip()
    # If no sentence boundary, ensure it ends with a period
    text = text.strip()
    if text and text[-1] not in ".!?":
        return text + "."
    return text


def enforce_answer_length(text: str, answer_profile: dict) -> str:
    """Trim responses to avoid mid-sentence truncation and enforce max words."""
    if not text:
        return text
    max_words = answer_profile.get("max_words")
    if not max_words:
        return _trim_to_sentence_boundary(text)

    words = text.split()
    if len(words) <= max_words:
        return _trim_to_sentence_boundary(text)

    clipped = " ".join(words[:max_words]).strip()
    return _trim_to_sentence_boundary(clipped)


def normalize_answer_format(text: str) -> str:
    """Normalize model output into cleaner multiline markdown bullets."""
    if not text:
        return text

    normalized = str(text).replace("\r\n", "\n").strip()

    bullet_markers = re.findall(r"(?:\*|•)\s+", normalized)
    if len(bullet_markers) >= 2:
        # Convert inline star/dot bullets into newline bullets.
        normalized = re.sub(r"\s+(?:\*|•)\s+", "\n* ", normalized)
        # Convert leading star/dot bullets to markdown star bullets.
        normalized = re.sub(r"(?m)^\s*(?:\*|•)\s+", "* ", normalized)

    # Ensure bullet section starts on a fresh line after intro text.
    first_bullet_idx = normalized.find("* ")
    if first_bullet_idx > 0:
        prev_chunk = normalized[:first_bullet_idx].rstrip()
        if prev_chunk and not prev_chunk.endswith("\n\n"):
            normalized = prev_chunk + "\n\n" + normalized[first_bullet_idx:]

    # Collapse excessive blank lines.
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    return normalized.strip()


def normalize_class_label(class_label):
    """Normalize class label to (class_num, class_display, class_normalized)."""
    if not class_label:
        return None, None, None

    class_str = str(class_label).strip().upper()

    roman_to_num = {
        'VI': 6, 'VII': 7, 'VIII': 8, 'IX': 9,
        'X': 10, 'XI': 11, 'XII': 12
    }

    for roman, num in roman_to_num.items():
        if re.search(rf"\b{roman}\b", class_str):
            return num, f"Class {num}", f"class-{num}"

    digit_match = re.search(r"\b(6|7|8|9|10|11|12)\s*(?:ST|ND|RD|TH)?\b", class_str)
    if digit_match:
        class_num = int(digit_match.group(1))
        return class_num, f"Class {class_num}", f"class-{class_num}"

    return None, None, None


def extract_class_filter(user_query: str):
    """Extract class filter from query text."""
    if not user_query:
        return None

    query_lower = user_query.lower()
    class_patterns = [
        r"class\s*(\d+)",
        r"std\s*(\d+)",
        r"grade\s*(\d+)",
        r"(\d+)(?:st|nd|rd|th)\s*class",
        r"class\s*(vi|vii|viii|ix|x|xi|xii)",
    ]

    for pattern in class_patterns:
        match = re.search(pattern, query_lower)
        if not match:
            continue
        class_num, _, class_normalized = normalize_class_label(match.group(1))
        if class_num and 6 <= class_num <= 12:
            return class_normalized

    return None


def resolve_class_filter(selected_class, query):
    """Resolve class filter from selected value first, then query extraction."""
    if selected_class:
        if isinstance(selected_class, list):
            resolved_classes = []
            for c in selected_class:
                if not c or str(c).strip().lower() in ("all", "all classes"):
                    continue
                _, _, normalized = normalize_class_label(c)
                if normalized and normalized not in resolved_classes:
                    resolved_classes.append(normalized)
            if resolved_classes:
                return resolved_classes if len(resolved_classes) > 1 else resolved_classes[0]
            return None
        elif isinstance(selected_class, str):
            if selected_class.strip().lower() in ("all", "all classes", ""):
                return None
            if "," in selected_class:
                resolved_classes = []
                for c in selected_class.split(","):
                    _, _, normalized = normalize_class_label(c)
                    if normalized and normalized not in resolved_classes:
                        resolved_classes.append(normalized)
                if resolved_classes:
                    return resolved_classes if len(resolved_classes) > 1 else resolved_classes[0]
            else:
                _, _, normalized = normalize_class_label(selected_class)
                if normalized:
                    return normalized

    return extract_class_filter(query)


def resolve_single_subject(s: str) -> str:
    """Map a subject name to canonical Pinecone NCERT namespace."""
    valid_map = {ns.lower(): ns for ns in EDU_NAMESPACES}
    subject_raw = str(s or "").strip().lower()
    if not subject_raw or subject_raw in {"all", "all subjects", "subject"}:
        return ""

    normalized = subject_raw.replace("ncert", "").strip()
    aliases = {
        "political science": "polity",
        "civics": "polity",
        "polity": "polity",
        "eco": "economics",
        "economy": "economics",
        "economics": "economics",
        "geo": "geography",
        "geography": "geography",
        "history": "history",
    }
    candidate = aliases.get(normalized, normalized)
    return valid_map.get(candidate, "")


def resolve_subject_namespaces(raw_subjects, explicit_namespace="") -> tuple[list[str], bool]:
    """Resolve effective namespaces from single or multiple subjects.

    Returns:
        (namespaces_list: list[str], is_strict_subject: bool)
    """
    if explicit_namespace and str(explicit_namespace).strip().lower() not in {"", "all"}:
        matched = resolve_single_subject(str(explicit_namespace))
        if matched:
            return [matched], True

    if not raw_subjects:
        return EDU_NAMESPACES, False

    if isinstance(raw_subjects, list):
        items = [str(x).strip() for x in raw_subjects if str(x).strip()]
    elif isinstance(raw_subjects, str):
        items = [str(x).strip() for x in raw_subjects.split(',') if str(x).strip()]
    else:
        items = []

    if not items:
        return EDU_NAMESPACES, False

    if any(item.lower() in {"all", "all subjects", "subject"} for item in items):
        return EDU_NAMESPACES, False

    resolved = []
    for item in items:
        ns = resolve_single_subject(item)
        if ns and ns not in resolved:
            resolved.append(ns)

    # If user selected specific subjects, strict is True!
    # They explicitly selected their subjects, so only those must be queried.
    return resolved, True


def resolve_subject_namespace(selected_subject, explicit_namespace=""):
    """Backward-compatible single namespace resolver."""
    namespaces, _ = resolve_subject_namespaces(selected_subject, explicit_namespace)
    return namespaces[0] if namespaces and len(namespaces) == 1 else ""


def filter_sources_by_score(sources, min_score):
    """Keep only sufficiently relevant sources based on similarity score."""
    filtered = []
    for source in sources or []:
        try:
            score = float(source.get('score', 0) or 0)
        except Exception:
            score = 0.0
        if score >= min_score:
            filtered.append(source)
    return filtered


def prepend_disclaimer(text, disclaimer):
    if not disclaimer:
        return text
    base = (text or "").strip()
    if not base:
        return f"⚠️ {disclaimer}"
    return f"⚠️ {disclaimer}\n\n{base}"


def sanitize_model_identity_text(text):
    """Remove model/provider self-identification from user-facing answers."""
    if not text:
        return text

    cleaned = re.sub(r"(?im)^.*\\b(chatgpt|openai)\\b.*\\n?", "", str(text)).strip()
    cleaned = re.sub(r"(?i)\\bi\\s+am\\s+chatgpt\\b", "I am your educational assistant", cleaned)
    cleaned = re.sub(r"(?i)\\bby\\s+openai\\b", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def query_source_overlap_count(query: str, source: dict) -> int:
    """Count meaningful keyword overlap between query and a source payload."""
    query_tokens = set(re.findall(r"[a-z0-9']+", str(query or "").lower()))
    if not query_tokens:
        return 0

    stop_words = {
        'the', 'a', 'an', 'is', 'are', 'was', 'were', 'what', 'why', 'how',
        'you', 'your', 'from', 'with', 'for', 'and', 'or', 'to', 'of', 'in',
        'on', 'this', 'that', 'these', 'those', 'about', 'can', 'could',
        'should', 'would', 'tell', 'me', 'explain', 'describe', 'difference'
    }
    query_keywords = {t for t in query_tokens if len(t) > 2 and t not in stop_words}
    if not query_keywords:
        return 0

    metadata = source.get('metadata', {}) if isinstance(source, dict) else {}
    source_text = " ".join([
        str(source.get('text_preview', '')),
        str(source.get('full_text', '')),
        str(source.get('subject', '')),
        str(source.get('chapter_name', '')),
        str(source.get('topic', '')),
        str(metadata.get('subject', '')),
        str(metadata.get('chapter_name', '')),
        str(metadata.get('topic', '')),
    ]).lower()

    if not source_text.strip():
        return 0

    source_tokens = set(re.findall(r"[a-z0-9']+", source_text))
    return len(query_keywords.intersection(source_tokens))


def get_answer_length_profile(answer_length_mode):
    mode = str(answer_length_mode or "normal").strip().lower().replace("-", "_").replace(" ", "_")
    return ANSWER_LENGTH_PROFILES.get(mode, ANSWER_LENGTH_PROFILES["normal"]), mode if mode in ANSWER_LENGTH_PROFILES else "normal"


def trim_context_from_sources(sources, max_chars):
    """Build compact context under a char budget to control token usage safely."""
    selected_blocks = []
    total_chars = 0

    for idx, source in enumerate(sources, 1):
        metadata = source.get('metadata', {}) if isinstance(source, dict) else {}
        content = (
            metadata.get('content')
            or metadata.get('text')
            or source.get('full_text')
            or source.get('text_preview')
            or ""
        )
        if not content:
            continue

        content = str(content).strip()
        if not content:
            continue

        content_budget = min(1800, max(300, max_chars // 3))
        clipped = content[:content_budget]
        block = (
            f"[Source {idx}] "
            f"Subject: {metadata.get('subject', source.get('subject', ''))} | "
            f"Class: {metadata.get('class', source.get('class', ''))} | "
            f"Chapter: {metadata.get('chapter', source.get('chapter', ''))}\n"
            f"{clipped}"
        )

        projected = total_chars + len(block) + 2
        if projected > max_chars and selected_blocks:
            break
        selected_blocks.append(block)
        total_chars = projected

    return "\n\n".join(selected_blocks)


def is_greeting_or_casual(query: str) -> tuple[bool, str, str]:
    """Robustly detect greeting/casual/meta queries and return (matched, response, intent_label)."""
    query_lower = query.lower().strip()
    tokens = re.findall(r"[a-z0-9']+", query_lower)
    token_set = set(tokens)
    word_count = len(tokens)

    if not query_lower:
        return False, "", "academic_query"

    academic_terms = {
        'polity', 'history', 'geography', 'economics', 'science', 'math', 'physics',
        'chemistry', 'biology', 'constitution', 'democracy', 'photosynthesis',
        'chapter', 'class', 'ncert', 'exam', 'pyq', 'syllabus', 'topic', 'resource'
    }

    provider_terms = {
        'chatgpt', 'openai', 'gpt', 'gemini', 'claude', 'copilot', 'groq',
        'llama', 'model', 'ai', 'assistant', 'bot'
    }

    has_provider_term = any(term in token_set for term in provider_terms)
    has_academic_term = any(term in token_set for term in academic_terms)

    # ---- 1) Meta identity/provider/comparison intent (highest priority) ----
    identity_patterns = [
        r"\bwho\s+are\s+you\b", r"\bwhat\s+are\s+you\b",
        r"\bwhat\s+is\s+your\s+name\b", r"\bwhats\s+your\s+name\b",
        r"\bwho\s+(made|created|built|developed)\s+you\b",
        r"\bwhat\s+can\s+you\s+do\b", r"\bwhat\s+do\s+you\s+do\b",
        r"\baap\s+kaun\s+ho\b", r"\btum\s+kaun\s+ho\b",
        r"\bnaam\s+kya\s+hai\b",
        r"\bkisne\s+banaya\b", r"\bkisne\s+banaya\s+tumhe\b"
    ]

    comparison_patterns = [
        r"\bdifference\b.*\b(chatgpt|openai|gpt|gemini|claude|copilot|ai)\b",
        r"\bdifferent\b.*\b(chatgpt|openai|gpt|gemini|claude|copilot|ai)\b",
        r"\bhow\s+are\s+you\s+different\b",
        r"\bhow\s+are\s+you\s+better\b",
        r"\bbetter\s+than\b.*\b(chatgpt|openai|gpt|gemini|claude|copilot|ai)\b",
        r"\bgeneral\s*[- ]?purpose\s+ai\b",
        r"\bcompare\b.*\b(chatgpt|openai|gpt|gemini|claude|copilot|ai)\b",
        r"\bvs\b\s*(chatgpt|openai|gpt|gemini|claude|copilot|ai)\b",
        r"\bversus\b\s*(chatgpt|openai|gpt|gemini|claude|copilot|ai)\b",
    ]

    provider_identity_patterns = [
        r"\bare\s+you\s+ai\b",
        r"\byou\s+are\s+ai\b",
        r"\byou\s+are\s+an\s+ai\b",
        r"\byou'?re\s+ai\b",
        r"\byou\s+are\s+not\s+human\b",
        r"\byou\s+are\s+ai\s+not\s+human\b",
        r"\bare\s+you\s+(open\s*ai|openai|chatgpt|gpt|groq|llama)\b",
        r"\byou\s+are\s+(open\s*ai|openai|chatgpt)\b",
        r"\bwhich\s+model\s+are\s+you\b",
        r"\bwhat\s+model\s+are\s+you\b",
        r"\bwhich\s+ai\s+model\b",
        r"\bmodel\s+name\b",
    ]

    meta_pronouns = {'you', 'your', 'u', 'tum', 'aap'}
    looks_like_short_meta_assertion = (
        word_count <= 10
        and not has_academic_term
        and (has_provider_term or 'human' in token_set)
        and bool(token_set.intersection(meta_pronouns))
    )

    matched_identity = any(re.search(pattern, query_lower) for pattern in identity_patterns)
    matched_provider_identity = any(re.search(pattern, query_lower) for pattern in provider_identity_patterns)
    matched_comparison = any(re.search(pattern, query_lower) for pattern in comparison_patterns)

    comparison_intent = (
        matched_comparison
        or (
            has_provider_term
            and ('you' in token_set or 'your' in token_set)
            and any(word in token_set for word in {'better', 'difference', 'different', 'compare', 'vs', 'versus'})
        )
    )

    if matched_identity or matched_provider_identity or looks_like_short_meta_assertion or comparison_intent:
        if comparison_intent:
            return True, (
                "Good question. General-purpose AI can be better for broad/open-ended tasks.\n\n"
                "Where **Pratiyogita Gyan** is better for exam prep:\n"
                "• More syllabus-focused (NCERT + PYQ style)\n"
                "• More concise exam-oriented explanations\n"
                "• Better class/subject-filtered guidance\n"
                "• Less generic detours in study answers\n\n"
                "Where general-purpose AI can be better:\n"
                "• Creative writing and non-academic conversation\n"
                "• Wider general-topic exploration\n\n"
                "For serious exam revision, use me as your primary tool and cross-check key facts when needed."
            ), "meta_comparison"

        return True, (
            "Yes — I am an AI assistant.\n\n"
            "I’m **Pratiyogita Gyan** 🎓, built specifically for NCERT and exam preparation.\n\n"
            "I’m strongest at:\n"
            "• NCERT concept explanations\n"
            "• PYQ-focused practice help\n"
            "• Class-wise exam revision guidance\n\n"
            "I avoid unrelated general-chat content and stay focused on syllabus-oriented answers."
        ), "meta_identity"

    # ---- 2) Greetings / casual (conservative rules only) ----
    greeting_phrases = {
        'hi', 'hello', 'hey', 'hii', 'heya', 'howdy',
        'good morning', 'good afternoon', 'good evening', 'good night',
        'namaste', 'namaskar', 'pranam', 'ram ram', 'salaam', 'adaab'
    }

    if word_count <= 5 and not has_academic_term:
        if query_lower in greeting_phrases or any(query_lower.startswith(f"{g} ") for g in greeting_phrases):
            return True, (
                "Hello! 👋 I'm **Pratiyogita Gyan**, your NCERT learning assistant.\n\n"
                "I can help with concepts, PYQs, and exam preparation.\n"
                "What would you like to learn today?"
            ), "greeting"

    casual_patterns = [
        r"\bhow\s+are\s+you\b", r"\bhow\s+r\s+u\b", r"\bhow\s+you\s+doing\b",
        r"\bwhat'?s\s+up\b", r"\bwhats\s+up\b", r"\bwassup\b", r"\bsup\b",
        r"\bkaise\s+ho\b", r"\bkese\s+ho\b", r"\bkya\s+hal\s+hai\b"
    ]
    if word_count <= 8 and not has_academic_term and any(re.search(p, query_lower) for p in casual_patterns):
        return True, (
            "I'm doing great, thanks! 😊\n\n"
            "Ready to help with NCERT concepts, PYQs, and exam prep.\n"
            "Which topic should we start with?"
        ), "casual_chat"

    # ---- 3) Thank-you intent (strict token-level to avoid 'polity' -> 'ty') ----
    thank_tokens = {'thanks', 'thnx', 'ty', 'thanku', 'shukriya', 'dhanyavaad', 'dhanyawad'}
    thank_phrase_match = re.search(r"\bthank\s*(you|u)?\b", query_lower) is not None
    is_short_ack = word_count <= 4 and (
        thank_phrase_match or any(tok in token_set for tok in thank_tokens)
    )

    if is_short_ack and not has_academic_term:
        return True, (
            "You're welcome! 😊\n\n"
            "Ask me any topic from NCERT or PYQ practice whenever you're ready."
        ), "gratitude"

    # ---- 4) Very short non-educational filler ----
    casual_interjections = {'ok', 'okay', 'hmm', 'oh', 'wow', 'nice', 'cool', 'great', 'acha', 'accha'}
    if word_count <= 2 and token_set.intersection(casual_interjections) and not has_academic_term:
        return True, (
            "I'm here to help you study! 📖\n\n"
            "Ask a topic like: 'Explain federalism', 'What is polity?', or 'PYQ on Constitution'."
        ), "casual_short"

    return False, "", "academic_query"


def build_generation_prompt(context: str, query: str, answer_profile: dict, answer_mode: str = "normal", best_match_score: float = 0.0, source_metadata: dict = None):
    """Create compact, completion-safe prompt for accurate educational answers with clarity checks."""
    
    # Detect unclear/short queries with low match quality
    query_words = query.strip().split()
    is_very_short = len(query_words) <= 2
    is_low_quality = best_match_score > 0 and best_match_score < 0.4
    
    # Extract topic for intelligent guessing
    likely_topic = ""
    if source_metadata:
        likely_topic = source_metadata.get('topic', '') or source_metadata.get('chapter_name', '')
    
    # For unclear queries, use a completely different prompt format
    if is_very_short and is_low_quality and likely_topic:
        return (
            "You are a helpful NCERT learning assistant. The user's query appears to have typos or is unclear.\n\n"
            f"User Query: '{query}' (appears to be a typo)\n"
            f"Most Relevant Topic Found: '{likely_topic}'\n\n"
            "INSTRUCTIONS - Follow this EXACT format:\n\n"
            "Line 1: 🤔 I noticed your query \"{query}\" might have a typo. Did you mean \"{topic}\"?\n\n"
            "Line 2-4: [Provide a brief 2-3 sentence answer about {topic} based on the context below]\n\n"
            "Last line: If this isn't what you're looking for, please rephrase your question.\n\n"
            f"Context:\n{context if context else 'No context available.'}\n\n"
            "Generate response now:"
        ).format(query=query, topic=likely_topic)
    
    # For very low quality matches without clear topic
    elif is_very_short and is_low_quality:
        return (
            "You are a helpful NCERT learning assistant. The user's query is unclear.\n\n"
            f"User Query: '{query}'\n\n"
            "INSTRUCTIONS - Follow this EXACT format:\n\n"
            "🤔 Your query \"{query}\" is too short or unclear. Please provide more details so I can help you better.\n\n"
            "For example:\n"
            "- What specific topic are you asking about?\n"
            "- Which subject or chapter?\n"
            "- Can you rephrase with a complete question?\n\n"
            "Generate response now:"
        ).format(query=query)
    
    # Standard prompt for clear queries
    context_warning = ""
    if best_match_score > 0 and best_match_score < 0.3:
        context_warning = f"\n⚠️ Note: Context relevance is low ({best_match_score:.1%}). Answer may not be fully accurate.\n\n"
    
    min_words = answer_profile.get("min_words")
    max_words = answer_profile.get("max_words")
    word_target = ""
    if min_words and max_words:
        word_target = f"Target length: {min_words}-{max_words} words."

    format_hint = answer_profile.get("format_hint", "")
    format_line = f"Format: {format_hint}." if format_hint else ""

    mode_contracts = {
        "very_short": (
            "Output contract for very_short:\n"
            "- No heading.\n"
            "- Return 4-5 bullets only.\n"
            "- Each bullet one sentence, high signal, exam-focused.\n"
            "- End with one short takeaway sentence.\n"
            "- Keep total within 75-135 words."
        ),
        "short": (
            "Output contract for short:\n"
            "- Start with exactly 2 intro sentences.\n"
            "- Then return 5-6 bullets.\n"
            "- End with one takeaway line.\n"
            "- Keep total within 160-250 words."
        ),
        "normal": (
            "Output contract for normal:\n"
            "- Start with 1 compact intro paragraph (3-4 sentences).\n"
            "- Then return 6-8 bullets with clear detail and examples where relevant.\n"
            "- End with '**Key Takeaways**' and exactly 2 short lines.\n"
            "- Keep total within 320-620 words."
        ),
        "explanatory": (
            "Output contract for explanatory:\n"
            "- Start with a fuller intro paragraph (4-5 sentences).\n"
            "- Then return 10-14 detailed bullets (concept + example/use-case).\n"
            "- End with '**Summary for Revision**' and exactly 3 lines, then one '**Exam Tip**' line.\n"
            "- Keep total within 700-1700 words."
        ),
    }
    mode_contract = mode_contracts.get(answer_mode, mode_contracts["normal"])

    formatting_rules = (
        "Formatting rules (must follow):\n"
        "1) Follow the output contract for the selected mode exactly.\n"
        "2) If using bullets, each bullet must be on a new line starting with '- '.\n"
        "4) Never write malformed headings like '*Introduction'. If headings are used, write them as bold markdown like '**Introduction**'.\n"
        "5) Keep a blank line between sections and keep the answer readable."
    )

    return (
        "You are an expert NCERT learning assistant. "
        "Use the provided context as the primary source of truth. "
        "Be direct, accurate, and student-friendly. "
        "Prioritize clarity, exam relevance, and revision usefulness. "
        "Never fabricate citations. "
        "Never mention model/provider names (e.g., ChatGPT, OpenAI, Groq). "
        "Do not exceed the word limit and end with a complete sentence.\n\n"
        f"Selected answer mode: {answer_mode}\n"
        f"Answer style: {answer_profile['instruction']}\n"
        f"{word_target}\n"
        f"{format_line}\n\n"
        f"{mode_contract}\n\n"
        f"{formatting_rules}\n\n"
        f"Question:\n{query}\n\n"
        f"{context_warning}"
        f"Context:\n{context if context else 'No relevant context retrieved.'}\n\n"
        "Provide the final answer now."
    )
    


def _answer_word_count(text: str) -> int:
    return len(re.findall(r"[a-zA-Z0-9']+", str(text or "")))


def _needs_answer_expansion(text: str, answer_profile: dict) -> bool:
    min_words = int(answer_profile.get("min_words") or 0)
    if min_words <= 0:
        return False
    soft_floor = max(40, int(min_words * 0.82))
    return _answer_word_count(text) < soft_floor


def _build_expansion_prompt(query: str, draft: str, answer_mode: str, answer_profile: dict) -> str:
    min_words = int(answer_profile.get("min_words") or 0)
    max_words = int(answer_profile.get("max_words") or 0)
    range_hint = f"{min_words}-{max_words}" if min_words and max_words else "the required"
    return (
        "Improve and expand the draft answer for students while keeping facts aligned with the original draft and context.\n"
        f"Mode: {answer_mode}\n"
        f"Target word range: {range_hint} words.\n"
        "Requirements:\n"
        "- Keep structure readable and exam-oriented.\n"
        "- Keep all key facts from draft; add missing clarity and context.\n"
        "- Include the required takeaway/summary section for this mode.\n"
        "- No provider/model mentions.\n\n"
        f"Question:\n{query}\n\n"
        f"Draft Answer:\n{draft}\n\n"
        "Return only the improved final answer."
    )


def generate_with_model_routing(query: str, context: str, answer_profile: dict, answer_mode: str = "normal", llm_temperature: float = 0.3, llm_top_p: float = 0.9, llm_max_tokens: int = 750, best_match_score: float = 0.0, source_metadata: dict = None):
    """Generate answer with provider routing: OpenAI (primary) -> Groq (fallback)."""
    prompt = build_generation_prompt(context, query, answer_profile, answer_mode, best_match_score, source_metadata)
    max_tokens = min(llm_max_tokens, answer_profile['max_tokens'])

    # 1) Primary: OpenAI
    openai_client = search_components.get('openai_client')
    if openai_client:
        try:
            response = openai_client.chat.completions.create(
                model=search_components.get('openai_model', 'gpt-4o-mini'),
                messages=[
                    {"role": "system", "content": "You are a precise and helpful educational assistant."},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=max_tokens,
                temperature=llm_temperature,
                top_p=llm_top_p,
                timeout=int(os.getenv('OPENAI_TIMEOUT_SECONDS', '20')),
            )
            content = (response.choices[0].message.content or "").strip()
            if content:
                enable_expansion = os.getenv("ENABLE_ANSWER_EXPANSION", "0").lower() in {"1", "true", "yes"}
                if enable_expansion and _needs_answer_expansion(content, answer_profile):
                    try:
                        refine = openai_client.chat.completions.create(
                            model=search_components.get('openai_model', 'gpt-4o-mini'),
                            messages=[
                                {"role": "system", "content": "You are a precise and helpful educational assistant."},
                                {"role": "user", "content": _build_expansion_prompt(query, content, answer_mode, answer_profile)},
                            ],
                            max_tokens=max_tokens,
                            temperature=min(llm_temperature, 0.25),
                            top_p=llm_top_p,
                            timeout=int(os.getenv('OPENAI_TIMEOUT_SECONDS', '20')),
                        )
                        refined_content = (refine.choices[0].message.content or "").strip()
                        if refined_content:
                            content = refined_content
                    except Exception:
                        pass
                return content, "openai", None
        except Exception as e:
            app.logger.warning(f"OpenAI generation failed, trying fallback: {e}")

    # 2) Fallback: Groq
    groq_client = search_components.get('client')
    if groq_client:
        primary_model = search_components.get('groq_model', os.getenv('GROQ_MODEL_NAME', 'llama-3.3-70b-versatile'))
        candidate_models = [primary_model] + [
            m for m in ['llama-3.3-70b-versatile', 'llama-3.1-8b-instant', 'mixtral-8x7b-32768']
            if m != primary_model
        ]
        last_error = None
        for model_candidate in candidate_models:
            try:
                response = groq_client.chat.completions.create(
                    messages=[
                        {"role": "system", "content": "You are a precise and helpful educational assistant."},
                        {"role": "user", "content": prompt},
                    ],
                    model=model_candidate,
                    max_tokens=max_tokens,
                    temperature=llm_temperature,
                    top_p=llm_top_p,
                )
                content = (response.choices[0].message.content or "").strip()
                if content:
                    enable_expansion = os.getenv("ENABLE_ANSWER_EXPANSION", "0").lower() in {"1", "true", "yes"}
                    if enable_expansion and _needs_answer_expansion(content, answer_profile):
                        try:
                            refine = groq_client.chat.completions.create(
                                messages=[
                                    {"role": "system", "content": "You are a precise and helpful educational assistant."},
                                    {"role": "user", "content": _build_expansion_prompt(query, content, answer_mode, answer_profile)},
                                ],
                                model=model_candidate,
                                max_tokens=max_tokens,
                                temperature=min(llm_temperature, 0.25),
                                top_p=llm_top_p,
                            )
                            refined_content = (refine.choices[0].message.content or "").strip()
                            if refined_content:
                                content = refined_content
                        except Exception:
                            pass
                    return content, f"groq:{model_candidate}", None
            except Exception as e:
                last_error = e
                app.logger.warning(f"Groq generation failed with {model_candidate}: {e}")
                continue
        if last_error:
            return None, None, f"All LLM providers failed: {last_error}"

    return None, None, "No LLM provider configured"

def initialize_search_system():
    """Initialize all components needed for search"""
    global search_components, system_initialized
    
    is_production = os.getenv('FLASK_ENV') == 'production'
    
    try:
        if is_production:
            app.logger.info("🔧 Initializing search system...")
        else:
            print("🔧 Initializing search system...")
        
        # Load API keys
        openai_api_key, groq_api_key, pine_api_key = load_api_keys()
        
        # Initialize components only if API keys are available
        if pine_api_key:
            try:
                disable_ncert = os.getenv("DISABLE_NCERT_SEARCH", "0").lower() in {"1", "true", "yes"}

                def _log(msg):
                    if is_production:
                        app.logger.info(msg)
                    else:
                        print(msg)

                # Initialize Pinecone for RAG (NCERT) — skip if disabled
                if not disable_ncert:
                    try:
                        pc_rag = Pinecone(api_key=pine_api_key)
                        rag_index_name = os.getenv("RAG_INDEX_NAME", "ncert").strip()
                        # Verify index exists or fallback to 'ncert'
                        try:
                            rag_index = pc_rag.Index(rag_index_name)
                            rag_index.describe_index_stats()
                        except Exception as idx_err:
                            if rag_index_name != "ncert":
                                _log(f"⚠️ Index '{rag_index_name}' failed ({idx_err}), falling back to 'ncert'")
                                rag_index_name = "ncert"
                                rag_index = pc_rag.Index("ncert")
                            else:
                                raise idx_err

                        rag_model, embedding_backend = create_embedding_model()
                        search_components['rag_index'] = rag_index
                        search_components['rag_model'] = rag_model
                        search_components['rag_index_name'] = rag_index_name
                        search_components.pop('rag_error', None)
                        _log(f"✅ RAG embedding backend: {embedding_backend}")
                    except Exception as e:
                        err_msg = str(e)
                        _log(f"⚠️  Failed to initialize RAG/NCERT: {err_msg}")
                        search_components['rag_error'] = err_msg
                else:
                    msg = "NCERT search disabled (DISABLE_NCERT_SEARCH=1 in environment variables)"
                    _log(f"ℹ️  {msg}")
                    search_components['rag_error'] = msg
                
                # Initialize Pinecone for MCQ (support multiple indexes: pyq1, pyq2, pyq3, pyq4)
                pc_mcq = Pinecone(api_key=pine_api_key)
                raw_mcq_names = os.getenv('MCQ_INDEX_NAMES', 'pyq1,pyq2,pyq3,pyq4')
                mcq_index_names = [name.strip() for name in raw_mcq_names.split(',') if name.strip()]
                if not mcq_index_names:
                    mcq_index_names = [os.getenv('MCQ_INDEX_NAME', 'pyq1')]
                
                mcq_indexes = {}
                for name in mcq_index_names:
                    try:
                        mcq_indexes[name] = pc_mcq.Index(name)
                    except Exception as e:
                        _log(f"⚠️  Failed to connect to MCQ index '{name}': {e}")
                
                primary_mcq_index = mcq_indexes.get('pyq1') or (list(mcq_indexes.values())[0] if mcq_indexes else None)
                search_components['mcq_index'] = primary_mcq_index
                search_components['mcq_indexes'] = mcq_indexes

                try:
                    mcq_model, mcq_backend = create_mcq_embedding_model()
                    # Verify MCQ model dimension by encoding a test query
                    test_embedding = encode_query(mcq_model, "test")
                    mcq_actual_dim = len(test_embedding)
                    mcq_expected_dim = int(os.getenv("NVIDIA_EMBED_DIMENSION", "768"))

                    _log(f"✅ MCQ embedding backend: {mcq_backend}")
                    _log(f"✅ MCQ embedding dimension: {mcq_actual_dim} (expected: {mcq_expected_dim})")
                    if mcq_actual_dim != mcq_expected_dim:
                        msg = f"⚠️  MCQ dimension mismatch! Got {mcq_actual_dim}, expected {mcq_expected_dim}. Pinecone queries may fail."
                        if is_production:
                            app.logger.warning(msg)
                        else:
                            print(msg)

                    search_components['mcq_model'] = mcq_model
                    search_components['mcq_backend'] = mcq_backend
                except Exception as model_err:
                    _log(f"⚠️  MCQ embedding model initialization warning: {model_err}")

                _log(f"✅ Connected to {len(mcq_indexes)} MCQ indexes: {list(mcq_indexes.keys())}")
                
                if is_production:
                    app.logger.info("✅ Pinecone components initialized")
                else:
                    print("✅ Pinecone components initialized")
            except Exception as e:
                error_msg = f"⚠️  Failed to initialize Pinecone: {str(e)}"
                if is_production:
                    app.logger.warning(error_msg)
                else:
                    print(error_msg)
        
        # Initialize OpenAI primary client
        if openai_api_key and OpenAI is not None:
            try:
                openai_timeout = float(os.getenv("OPENAI_TIMEOUT_SECONDS", "20"))
                search_components['openai_client'] = OpenAI(api_key=openai_api_key, timeout=openai_timeout)
                search_components['openai_model'] = os.getenv('OPENAI_MODEL_NAME', 'gpt-4o-mini')
                if is_production:
                    app.logger.info("✅ OpenAI client initialized")
                else:
                    print("✅ OpenAI client initialized")
            except Exception as e:
                error_msg = f"⚠️  Failed to initialize OpenAI client: {str(e)}"
                if is_production:
                    app.logger.warning(error_msg)
                else:
                    print(error_msg)

        # Initialize Groq fallback client
        if groq_api_key:
            try:
                client = Groq(api_key=groq_api_key)
                search_components['client'] = client
                search_components['groq_model'] = os.getenv('GROQ_MODEL_NAME', 'llama-3.3-70b-versatile')
                
                if is_production:
                    app.logger.info("✅ Groq client initialized")
                else:
                    print("✅ Groq client initialized")
            except Exception as e:
                error_msg = f"⚠️  Failed to initialize Groq: {str(e)}"
                if is_production:
                    app.logger.warning(error_msg)
                else:
                    print(error_msg)
        
        system_initialized = True
        success_msg = "✅ Search system initialized successfully"
        if is_production:
            app.logger.info(success_msg)
        else:
            print(success_msg)
        return True
    except Exception as e:
        error_msg = f"❌ Failed to initialize search system: {str(e)}"
        if is_production:
            app.logger.error(error_msg)
        else:
            print(error_msg)
        system_initialized = True  # Still mark as initialized to allow API endpoints to work
        return False

def ensure_initialized():
    """Initialize the search system once (safe under Gunicorn)."""
    global system_initialized
    if system_initialized and 'rag_index' in search_components:
        return
    with _init_lock:
        if not system_initialized or 'rag_index' not in search_components:
            initialize_search_system()

@app.before_request
def _initialize_on_first_request():
    ensure_initialized()

# Search functions (adapted from search_query.py)
def semantic_search(index, model, query: str, n_results: int = 2, namespace: str = "", query_embedding=None):
    """Perform semantic search on Pinecone index"""
    if query_embedding is None:
        query_embedding = encode_query(model, query)
    
    if namespace:
        results = index.query(
            vector=query_embedding,
            top_k=n_results,
            include_metadata=True,
            namespace=namespace
        )
    else:
        results = index.query(
            vector=query_embedding,
            top_k=n_results,
            include_metadata=True
        )
    return results

def get_context_with_sources(results):
    """Extract context and sources from search results with improved formatting"""
    # Create structured context with clear separation and relevance indicators
    context_parts = []
    sources = []
    
    for i, match in enumerate(results['matches'], 1):
        metadata = match.get('metadata', {})
        text_content = metadata.get('content', metadata.get('text', metadata.get('question', '')))
        score = match.get('score', 0)
        
        # Add context with relevance indicator
        context_parts.append(f"[Source {i} - Relevance: {score:.2f}]\n{text_content}")
        
        # Prepare source information with rich metadata
        source_info = {
            'source': metadata.get('source', 'Unknown'),
            'chunk': metadata.get('chunk', 'Unknown'),
            'score': round(score, 3),
            'text_preview': text_content[:200] + "..." if len(text_content) > 200 else text_content,
            'full_text': text_content,
            # Add hierarchical metadata
            'namespace': match.get('namespace', metadata.get('namespace', '')),
            'subject': metadata.get('subject', ''),
            'class': metadata.get('class', ''),
            'unit': metadata.get('unit', ''),
            'chapter': metadata.get('chapter', ''),
            'chapter_name': metadata.get('chapter_name', ''),
            'topic': metadata.get('topic', ''),
            'hierarchy': metadata.get('hierarchy', ''),
            'content': metadata.get('content', text_content)
        }
        sources.append(source_info)
    
    # Join context with clear separators
    context = "\n\n" + "="*50 + "\n\n".join(context_parts) + "\n" + "="*50
    
    return context, sources

def get_prompt(context: str, query: str):
    """Generate enhanced prompt for LLM with better instruction clarity"""
    
    # Check if context seems relevant
    context_quality = "high" if len(context.strip()) > 200 else "limited"
    
    if context_quality == "limited":
        prompt = f"""You are an intelligent educational assistant specializing in NCERT content and competitive exam preparation.

**Current Situation:** The available context is limited, but you should still try to provide helpful educational guidance.

**Instructions:**
1. Review the available context carefully for any relevant information
2. Provide the best educational response possible based on what's available
3. If the context has some relevant information, expand on it with your educational knowledge
4. Structure your response clearly and make it educational
5. If the context is truly empty or completely unrelated, acknowledge this and provide general guidance on the topic if possible

**Available Context:**
{context}

**Student Question:** {query}

**Educational Response:** Based on the available information and educational best practices, let me help you with this question."""
    else:
        prompt = f"""You are an intelligent educational assistant specializing in NCERT content and competitive exam preparation. Your task is to provide comprehensive, accurate, and helpful responses based on the provided context.

**Instructions:**
1. Use the provided context as your primary source of information
2. Provide a detailed and comprehensive answer based on the context
3. Structure your response clearly with proper formatting
4. Include specific details, examples, and explanations from the context
5. Make your response educational and easy to understand
6. If the context only partially answers the question, provide what information you can
7. Always aim to be helpful and educational

**Context from Educational Documents:**
{context}

**Student Question:** {query}

**Educational Response:**"""
    
    return prompt

def build_fallback_response(context: str, sources: list, query: str) -> str:
    """Build a helpful fallback response when LLM is unavailable"""
    if sources:
        bullets = []
        for i, source in enumerate(sources, 1):
            preview = source.get('text_preview') or source.get('full_text') or ''
            subject = source.get('subject', '')
            chapter = source.get('chapter', '')
            if preview:
                header = f"**Source {i}**"
                if subject:
                    header += f" - {subject}"
                if chapter:
                    header += f" (Chapter: {chapter})"
                bullets.append(f"{header}\n{preview[:400]}...")
        
        if bullets:
            return (
                "⚠️ **AI service temporarily unavailable**\n\n"
                "However, I found relevant information from NCERT materials:\n\n"
                + "\n\n---\n\n".join(bullets) + 
                "\n\n---\n\n📚 *Tip: The AI will provide a more comprehensive answer when the service is restored.*"
            )
    
    if context and context.strip():
        return (
            "⚠️ **AI service temporarily unavailable**\n\n"
            "Here's the relevant context from NCERT materials:\n\n"
            f"{context.strip()[:1000]}\n\n"
            "📚 *For a detailed explanation, please try again in a moment.*"
        )
    
    # No context found at all
    return (
        "⚠️ **Unable to process your request**\n\n"
        "I couldn't find relevant NCERT content for your query, and the AI service is temporarily unavailable.\n\n"
        "**Suggestions:**\n"
        "• Try rephrasing your question\n"
        "• Specify the subject or class (e.g., 'Class 10 democracy')\n"
        "• Ask about specific NCERT topics\n"
        "• Try again in a few moments\n\n"
        "**Example queries:**\n"
        "• 'Explain federalism in India'\n"
        "• 'What is photosynthesis?'\n"
        "• 'PYQ on Indian Constitution'"
    )

@app.route("/api/health", methods=["GET"])
def health_check():
    """Enhanced health check endpoint"""
    if not system_initialized:
        ensure_initialized()
    health_status = {
        "status": "healthy",
        "system_initialized": system_initialized,
        "timestamp": time.time(),
        "version": "1.0.0"
    }
    
    # Check individual components
    components = {}
    
    if system_initialized:
        try:
            # Check Pinecone connection
            if 'rag_index' in search_components:
                rag_stats = _get_index_stats_cached(search_components['rag_index'], 'rag_index_stats', ttl_seconds=60)
                components['rag_index'] = {
                    "status": "healthy",
                    "index_name": search_components.get('rag_index_name', 'ncert'),
                    "total_vectors": getattr(rag_stats, 'total_vector_count', 0) if rag_stats else 0
                }
            else:
                rag_err = search_components.get('rag_error')
                reason_str = f"RAG index not connected: {rag_err}" if rag_err else "RAG index not connected. Check PINECONE_API_KEY, NVIDIA_API_KEY, and RAG_INDEX_NAME in Vercel Environment Variables."
                components['rag_index'] = {
                    "status": "unavailable",
                    "reason": reason_str
                }
                health_status["status"] = "degraded"
            
            if 'mcq_indexes' in search_components and search_components['mcq_indexes']:
                total_mcq_vecs = 0
                index_details = {}
                for idx_n, idx_o in search_components['mcq_indexes'].items():
                    try:
                        st = _get_index_stats_cached(idx_o, f'mcq_stats_{idx_n}', ttl_seconds=60)
                        cnt = getattr(st, 'total_vector_count', None)
                        if cnt is None and isinstance(st, dict):
                            cnt = st.get('total_vector_count', 0)
                        cnt = cnt or 0
                        total_mcq_vecs += cnt
                        index_details[idx_n] = cnt
                    except Exception:
                        pass
                components['mcq_index'] = {
                    "status": "healthy", 
                    "total_vectors": total_mcq_vecs,
                    "indexes": index_details
                }
            elif 'mcq_index' in search_components:
                mcq_stats = _get_index_stats_cached(search_components['mcq_index'], 'mcq_index_stats', ttl_seconds=60)
                components['mcq_index'] = {
                    "status": "healthy", 
                    "total_vectors": getattr(mcq_stats, 'total_vector_count', 0) if mcq_stats else 0
                }
            else:
                components['mcq_index'] = {
                    "status": "unavailable",
                    "reason": "MCQ index not connected. Check PINECONE_API_KEY in Vercel Environment Variables."
                }
            
            # Check models
            if 'rag_model' in search_components:
                components['rag_model'] = {"status": "healthy"}
            else:
                rag_err = search_components.get('rag_error')
                model_reason = f"RAG embedding model not initialized: {rag_err}" if rag_err else "RAG embedding model not initialized. Check NVIDIA_API_KEY in Vercel Environment Variables."
                components['rag_model'] = {
                    "status": "unavailable",
                    "reason": model_reason
                }
            if 'mcq_model' in search_components:
                components['mcq_model'] = {"status": "healthy"}
            if 'openai_client' in search_components:
                components['openai_client'] = {"status": "healthy"}
            else:
                components['openai_client'] = {"status": "unavailable"}
            if 'client' in search_components:
                components['groq_client'] = {"status": "healthy"}
            else:
                components['groq_client'] = {"status": "unavailable"}

            if 'openai_client' not in search_components and 'client' not in search_components:
                health_status["status"] = "degraded"
                
        except Exception as e:
            health_status["status"] = "degraded"
            health_status["error"] = str(e)
    else:
        health_status["status"] = "initializing"
    
    health_status["components"] = components
    
    status_code = 200 if health_status["status"] in ("healthy", "degraded") else 503
    return jsonify(health_status), status_code

@app.route("/api/search", methods=["POST"])
@rate_limit(max_requests=20, window_seconds=60)
def search():
    """Handle search queries - return RAG response and related MCQs separately"""
    global search_components
    
    if not system_initialized:
        return jsonify({
            "error": "Search system not initialized",
            "message": "Backend is starting up or API keys are not configured. Please check server logs."
        }), 500
    
    # Pinecone components availability
    rag_available = 'rag_index' in search_components and 'rag_model' in search_components
    mcq_available = 'mcq_index' in search_components and 'mcq_model' in search_components
    pinecone_available = rag_available or mcq_available
    request_id = uuid.uuid4().hex[:12]
    start_time = time.time()
    
    data = request.get_json(silent=True) or {}
    if not data:
        return jsonify({"error": "No JSON data provided"}), 400
    
    # Input validation
    query = str(data.get("query", "")).strip()
    if not query:
        return jsonify({"error": "Query cannot be empty"}), 400
    if len(query) > 1000:
        return jsonify({"error": "Query too long (max 1000 characters)"}), 400
    
    n_results = safe_int(
        data.get("n_results", os.getenv("DEFAULT_N_RESULTS", "5")),
        default=5,
        min_value=1,
        max_value=20,
    )
    
    # Handle namespace - frontend sometimes sends dict instead of string
    namespace_raw = data.get("namespace", "")
    if isinstance(namespace_raw, dict):
        # Frontend sent dict, extract subject field or default to empty string
        namespace = ""
        if DEBUG_MODE:
            print(f"WARNING: Frontend sent dict for namespace: {namespace_raw}, using empty string")
    else:
        namespace = namespace_raw if isinstance(namespace_raw, str) else ""
    
    raw_classes = data.get("selected_classes") or data.get("classes") or data.get("selected_class")
    raw_subjects = data.get("selected_subjects") or data.get("subjects") or data.get("subject", "all")
    selected_class = raw_classes
    selected_subject = raw_subjects
    answer_length = data.get("answer_length", "normal")
    mcq_threshold = safe_float(
        data.get("mcq_threshold", os.getenv("DEFAULT_MCQ_THRESHOLD", "0.25")),
        default=0.25,
        min_value=0.0,
        max_value=1.0,
    )
    mcq_limit = safe_int(
        data.get("mcq_limit", os.getenv("DEFAULT_MCQ_LIMIT", "0")),
        default=0,
        min_value=0,
        max_value=100,
    )
    answer_settings = data.get("answer_settings", {}) or {}

    answer_profile, resolved_answer_length = get_answer_length_profile(answer_length)
    llm_temperature = safe_float(
        answer_settings.get("temperature", os.getenv("DEFAULT_ANSWER_TEMPERATURE", "0.3")),
        default=0.3,
        min_value=0.0,
        max_value=1.0,
    )
    llm_top_p = safe_float(
        answer_settings.get("top_p", os.getenv("DEFAULT_ANSWER_TOP_P", "0.9")),
        default=0.9,
        min_value=0.0,
        max_value=1.0,
    )
    # Enforce profile-specific token limits regardless of client overrides
    llm_max_tokens = answer_profile["max_tokens"]
    
    try:
        # Track routing decisions for observability
        decision_path = []

        # Check for greetings or casual/meta chat first
        is_casual, casual_response, intent_label = is_greeting_or_casual(query)
        decision_path.append(f"intent:{intent_label}")
        if is_casual:
            app.logger.info(
                "search_decision request_id=%s intent=%s provider=%s namespace=%s class=%s sources=%s",
                request_id,
                intent_label,
                "greeting_handler",
                "none",
                None,
                0,
            )
            return jsonify({
                "rag_response": casual_response,
                "sources": [],
                "mcq_results": [],
                "query": query,
                "namespace_used": "none",
                "class_filter_used": None,
                "answer_length_mode": "normal",
                "provider_used": "greeting_handler",
                "is_greeting": True,
                "intent": intent_label,
                "decision_path": decision_path,
                "best_score": 0.0,
                "request_id": request_id,
                "elapsed_ms": int((time.time() - start_time) * 1000),
            }), 200

        # General AI mode (zero subjects selected by user)
        # Bypass Pinecone NCERT RAG search completely for instant, direct AI generation!
        is_general_ai = bool(
            data.get("is_general_ai")
            or data.get("isGeneralAi")
            or data.get("general_ai")
            or (isinstance(data.get("selected_subjects"), list) and len(data.get("selected_subjects")) == 0 and "selected_subjects" in data)
            or (isinstance(data.get("subjects"), list) and len(data.get("subjects")) == 0 and "subjects" in data)
            or data.get("subject") == ""
            or str(data.get("subject", "")).strip().lower() in ("none", "no subject", "general", "general_ai", "general ai")
        )

        if is_general_ai:
            decision_path.append("general_ai:direct_fast_response_bypass_ncert")
            groq_client = search_components.get('client')
            openai_client = search_components.get('openai_client')

            system_prompt = (
                "You are an expert educational and competitive examination learning assistant (Pratiyogita Gyan General AI). "
                "Provide a direct, accurate, comprehensive, and student-friendly answer. "
                "Use clean markdown formatting with bold terms, bullet points, and well-organized sections. "
                "Never mention model or provider names (e.g., ChatGPT, OpenAI, Groq). End with a complete sentence."
            )

            rag_response = None
            provider_used = "none"

            if groq_client:
                try:
                    primary_model = search_components.get('groq_model', os.getenv('GROQ_MODEL_NAME', 'llama-3.3-70b-versatile'))
                    candidate_models = [primary_model] + [
                        m for m in ['llama-3.3-70b-versatile', 'llama-3.1-8b-instant', 'mixtral-8x7b-32768']
                        if m != primary_model
                    ]
                    for m in candidate_models:
                        try:
                            resp = groq_client.chat.completions.create(
                                messages=[
                                    {"role": "system", "content": system_prompt},
                                    {"role": "user", "content": query}
                                ],
                                model=m,
                                max_tokens=min(llm_max_tokens or 1000, 1400),
                                temperature=llm_temperature,
                                top_p=llm_top_p
                            )
                            rag_response = (resp.choices[0].message.content or "").strip()
                            if rag_response:
                                provider_used = f"groq:{m}"
                                break
                        except Exception as ex:
                            app.logger.warning(f"General AI attempt with {m} failed: {ex}")
                            continue
                except Exception as e:
                    app.logger.warning(f"General AI Groq call failed: {e}")

            if not rag_response and openai_client:
                try:
                    resp = openai_client.chat.completions.create(
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": query}
                        ],
                        model=search_components.get('openai_model', 'gpt-4o-mini'),
                        max_tokens=min(llm_max_tokens or 1000, 1400),
                        temperature=llm_temperature,
                        top_p=llm_top_p,
                        timeout=15
                    )
                    rag_response = (resp.choices[0].message.content or "").strip()
                    if rag_response:
                        provider_used = "openai"
                except Exception as e:
                    app.logger.warning(f"General AI OpenAI call failed: {e}")

            if not rag_response:
                rag_response = "I couldn't process your request right now. Please try again in a few moments."

            # Retrieve competitive exam PYQs for PYQ section practice
            mcq_results = []
            try:
                mcq_results = _fetch_pyq_questions(query=query, limit=mcq_limit or 50)
            except Exception as ex:
                app.logger.warning(f"General AI PYQ search notice: {ex}")

            elapsed_ms = int((time.time() - start_time) * 1000)
            app.logger.info(
                "search_decision request_id=%s intent=general_ai provider=%s pyqs=%s elapsed_ms=%s",
                request_id,
                provider_used,
                len(mcq_results),
                elapsed_ms
            )

            return jsonify({
                "rag_response": rag_response,
                "sources": [],
                "mcq_results": mcq_results,
                "query": query,
                "namespace_used": "none",
                "class_filter_used": None,
                "answer_length_mode": resolved_answer_length,
                "provider_used": provider_used,
                "is_general_ai": True,
                "decision_path": decision_path,
                "best_score": 0.0,
                "request_id": request_id,
                "elapsed_ms": elapsed_ms
            }), 200

        # Set a timeout for the entire operation
        timeout_seconds = 30  # 30 second timeout

        resolved_class_filter = resolve_class_filter(selected_class, query)
        effective_namespaces, strict_subject_selected = resolve_subject_namespaces(selected_subject, namespace)
        strict_class_selected = bool(resolved_class_filter)
        decision_path.append(f"subject_ns:{','.join(effective_namespaces) if effective_namespaces else 'all'}")
        decision_path.append(f"class_filter:{resolved_class_filter or 'none'}")

        retrieval_disclaimer = None
        fallback_reason = None

        disable_ncert = os.getenv("DISABLE_NCERT_SEARCH", "0").lower() in ("1", "true", "yes")
        
        if disable_ncert:
            decision_path.append("ncert_search:disabled_by_config")
            sources = []
            context = ""
            compact_context = ""
            best_score = 0.0
            source_metadata = None
            
            # Direct PYQ search using Nemotron embeddings
            if mcq_available:
                mcq_results = query_mcq(
                    search_components['mcq_index'],
                    search_components['mcq_model'],
                    query,
                    similarity_threshold=mcq_threshold,
                    top_k=mcq_limit
                )
            else:
                mcq_results = []
            
            # If PYQs found, construct context for LLM answer
            if mcq_results:
                pyq_context_parts = []
                for i, m in enumerate(mcq_results[:3], 1):
                    q = m.get('question', '')
                    opts = m.get('options', {})
                    opt_str = " ".join([f"({k}) {v}" for k, v in opts.items()]) if isinstance(opts, dict) else str(opts)
                    ans = m.get('answer', '') or m.get('correct_answer', '')
                    exp = m.get('explanation', '')
                    exam = m.get('exam_name', '')
                    yr = m.get('exam_year', '')
                    pyq_context_parts.append(f"PYQ Question #{i} ({exam} {yr}):\nQuestion: {q}\nOptions: {opt_str}\nCorrect Answer: {ans}\nExplanation: {exp}")
                compact_context = "\n\n".join(pyq_context_parts)
                decision_path.append(f"pyq_context_matches:{len(mcq_results)}")
            else:
                decision_path.append("pyq_context_matches:none")

        elif rag_available:
            # Precompute embedding once for RAG searches
            rag_query_embedding = encode_query(search_components['rag_model'], query)
            decision_path.append(f"strict_subject:{strict_subject_selected}")
            decision_path.append(f"strict_class:{strict_class_selected}")

            min_source_score = float(os.getenv("MIN_RAG_SOURCE_SCORE", "0.20"))
            min_top_score_strict = float(os.getenv("MIN_TOP_SOURCE_SCORE_STRICT", "0.22"))
            retrieval_disclaimer = None
            fallback_reason = None

            def _run_retrieval(target_namespace, target_class_filter, target_chunks):
                if not rag_available:
                    return "", []
                context_value, sources_value = search_rag_with_class_filter(
                    pinecone_index=search_components['rag_index'],
                    query_embedding=rag_query_embedding,
                    n_chunks=target_chunks,
                    namespace=target_namespace,
                    class_filter=target_class_filter,
                )
                filtered = filter_sources_by_score(sources_value, min_source_score)
                if not filtered and sources_value:
                    filtered = sources_value[:max(1, min(3, target_chunks))]
                return context_value, filtered

            retrieval_steps = []
            if strict_subject_selected or strict_class_selected:
                retrieval_steps.append((effective_namespaces, resolved_class_filter, n_results, "strict"))
                if strict_class_selected:
                    # Keep selected subjects strictly! Never query unselected subjects.
                    retrieval_steps.append((effective_namespaces, None, n_results + 3, "class_fallback"))
            else:
                retrieval_steps.append((effective_namespaces, resolved_class_filter, n_results, "default"))

            seen_steps = set()
            context = ""
            sources = []
            matched_step = None

            for step_namespace, step_class, step_chunks, step_label in retrieval_steps:
                step_key = (str(step_namespace), str(step_class), step_chunks)
                if step_key in seen_steps:
                    continue
                seen_steps.add(step_key)

                if DEBUG_MODE:
                    print(
                        f"DEBUG: Retrieval step={step_label}, namespace='{step_namespace}', "
                        f"class_filter='{step_class}', n_chunks={step_chunks}"
                    )
                decision_path.append(f"retrieval_try:{step_label}")

                context_try, sources_try = _run_retrieval(step_namespace, step_class, step_chunks)
                if sources_try:
                    context = context_try
                    sources = sources_try
                    matched_step = step_label
                    decision_path.append(f"retrieval_hit:{step_label}:{len(sources_try)}")
                    break

            if matched_step == "class_fallback":
                fallback_reason = "selected class"
                retrieval_disclaimer = (
                    "I couldn't find a strong match in your selected class. "
                    "Showing the closest available results from other classes in your selected subjects."
                )
            elif matched_step is None:
                context = ""
                sources = []
                decision_path.append("retrieval_hit:none")
        else:
            context, sources = "", []
            decision_path.append("retrieval_skipped:pinecone_unavailable")
        
        # Check timeout
        if time.time() - start_time > timeout_seconds:
            return jsonify({"error": "Request timeout"}), 408
        
        if not disable_ncert:
            compact_context = trim_context_from_sources(sources, max_chars=answer_profile['context_chars'])
            best_score = sources[0]['score'] if sources else 0.0
            source_metadata = sources[0] if sources else None

            if sources and best_score < min_top_score_strict:
                decision_path.append(f"strict_guard_drop:score={round(best_score,3)}")
                sources = []
                context = ""
                compact_context = ""
                best_score = 0.0
                source_metadata = None
                fallback_reason = fallback_reason or "low_relevance"
                retrieval_disclaimer = (
                    "I couldn't find a reliable match in indexed NCERT resources for this query. "
                    "The answer below is AI-generated guidance."
                )
            else:
                decision_path.append(f"sources_retained:{len(sources)}:best_score={round(best_score,3)}")

            decision_path.append(f"best_score:{round(best_score, 3)}")

        # Generate RAG/PYQ response using provider routing
        rag_response = None
        warning = None
        provider_used = None
        rag_response, provider_used, route_error = generate_with_model_routing(
            query=query,
            context=compact_context,
            answer_profile=answer_profile,
            answer_mode=resolved_answer_length,
            llm_temperature=llm_temperature,
            llm_top_p=llm_top_p,
            llm_max_tokens=llm_max_tokens,
            best_match_score=best_score,
            source_metadata=source_metadata if not disable_ncert else None,
        )

        if not rag_response:
            warning = route_error or "LLM unavailable"
            rag_response = build_fallback_response(compact_context, sources, query)
            decision_path.append("llm_fallback:context_builder")
        else:
            decision_path.append(f"llm_provider:{provider_used or 'unknown'}")

        if not disable_ncert and not sources:
            retrieval_disclaimer = (
                "Your query was not found in our indexed NCERT resources. "
                "The answer below is AI-generated guidance and may be less reliable than textbook-backed answers."
            )
            decision_path.append("disclaimer:no_indexed_sources")
        elif retrieval_disclaimer:
            decision_path.append("disclaimer:strict_filter_fallback")

        rag_response = sanitize_model_identity_text(rag_response)
        rag_response = prepend_disclaimer(rag_response, retrieval_disclaimer)
        rag_response = enforce_answer_length(rag_response, answer_profile)
        
        # In non-disabled mode, run MCQ search
        if not disable_ncert:
            mcq_query = query
            if sources and len(sources) > 0:
                top_source = sources[0]
                topic = top_source.get('topic', '')
                chapter_name = top_source.get('chapter_name', '')
                enhanced_terms = []
                if topic and len(topic) > 3:
                    enhanced_terms.append(topic)
                if chapter_name and len(chapter_name) > 3:
                    enhanced_terms.append(chapter_name)
                if enhanced_terms:
                    mcq_query = f"{query} {' '.join(enhanced_terms[:2])}"
                
            if mcq_available:
                mcq_results = query_mcq(
                    search_components['mcq_index'],
                    search_components['mcq_model'],
                    mcq_query,
                    mcq_threshold,
                    mcq_limit
                )
            else:
                mcq_results = []
        
        response_payload = {
            "rag_response": rag_response,
            "sources": sources,
            "mcq_results": mcq_results,
            "query": query,
            "namespace_used": effective_namespaces if strict_subject_selected else (namespace if namespace else "all"),
            "class_filter": resolved_class_filter,
            "answer_length": resolved_answer_length,
            "provider_used": provider_used,
            "retrieval_disclaimer": retrieval_disclaimer,
            "fallback_reason": fallback_reason,
            "intent": intent_label,
            "decision_path": decision_path,
            "best_score": round(float(best_score), 3),
            "source_count": len(sources),
            "search_settings": {
                "n_results": n_results,
                "mcq_threshold": mcq_threshold,
                "mcq_limit": mcq_limit
            },
            "answer_settings": {
                "temperature": llm_temperature,
                "top_p": llm_top_p,
                "max_tokens": llm_max_tokens
            },
            "timestamp": time.time(),
            "request_id": request_id,
            "elapsed_ms": int((time.time() - start_time) * 1000),
        }
        if not rag_available and not mcq_available:
            warning = (warning + " | " if warning else "") + "Pinecone unavailable; returning LLM-only response"
        if warning:
            response_payload["warning"] = warning

        app.logger.info(
            "search_decision request_id=%s intent=%s provider=%s ns=%s class=%s best_score=%.3f sources=%s path=%s",
            request_id,
            intent_label,
            provider_used or "none",
            ','.join(effective_namespaces) if effective_namespaces else "all",
            resolved_class_filter or "none",
            float(best_score),
            len(sources),
            " > ".join(decision_path[:12]),
        )

        return jsonify(response_payload), 200
        
    except Exception as e:
        app.logger.error(f"Error in search endpoint: {str(e)}")
        # Return user-friendly error message
        return jsonify({
            "error": "Sorry, I couldn't process your request. Could you please rephrase your question?",
            "suggestions": [
                "Tell me about the Ganga river",
                "Explain photosynthesis",
                "What is democracy?",
                "Describe the water cycle"
            ],
            "technical_error": str(e) if DEBUG_MODE else None
        }), 500


@app.route('/api/class-options', methods=['GET'])
def get_class_options():
    """Return available normalized class filters for chat retrieval."""
    return jsonify({"classes": CLASS_OPTIONS}), 200

@app.route("/api/total-questions", methods=["GET"])
def get_total_questions():
    """Get total number of questions in the MCQ database across all indexes"""
    global search_components
    
    cached = _get_cached_value('api_total_questions_resp')
    if cached is not None:
        return jsonify(cached), 200

    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    try:
        total_questions = get_all_mcq_total_vectors()
        
        res_data = {
            "total_questions": total_questions,
            "total_pyqs": total_questions,
            "status": "success",
            "timestamp": time.time()
        }
        _set_cached_value('api_total_questions_resp', res_data, ttl_seconds=30)
        return jsonify(res_data), 200
        
    except Exception as e:
        app.logger.error(f"Error getting total questions: {str(e)}")
        return jsonify({
            "error": f"Failed to get total questions: {str(e)}",
            "total_questions": 0,
            "total_pyqs": 0
        }), 500

@app.route("/api/search-settings", methods=["GET"])
def get_search_settings():
    """Expose active search and answer-generation settings."""
    return jsonify({
        "search": {
            "n_results": int(os.getenv("DEFAULT_N_RESULTS", "5")),
            "mcq_threshold": float(os.getenv("DEFAULT_MCQ_THRESHOLD", "0.25")),
            "mcq_limit": int(os.getenv("DEFAULT_MCQ_LIMIT", "0"))
        },
        "answer_generation": {
            "temperature": float(os.getenv("DEFAULT_ANSWER_TEMPERATURE", "0.3")),
            "top_p": float(os.getenv("DEFAULT_ANSWER_TOP_P", "0.9")),
            "max_tokens": int(os.getenv("DEFAULT_ANSWER_MAX_TOKENS", "1500"))
        },
        "answer_length_modes": [
            {
                "value": key,
                "label": value["label"],
                "max_tokens": value["max_tokens"],
                "min_words": value.get("min_words"),
                "max_words": value.get("max_words"),
                "context_chars": value.get("context_chars")
            }
            for key, value in ANSWER_LENGTH_PROFILES.items()
        ],
        "model_routing": {
            "primary": "openai",
            "fallback": "groq"
        },
        "notes": {
            "mcq_limit": "0 means no hard cap; returns all matches above threshold"
        }
    }), 200

@app.route("/api/stats", methods=["GET"])
def get_stats():
    """Get system statistics"""
    global search_components
    
    cached = _get_cached_value('api_stats_resp')
    if cached is not None:
        return jsonify(cached), 200

    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    try:
        total_questions = get_all_mcq_total_vectors()
        total_books = 0
        rag_index = search_components.get('rag_index')
        
        if rag_index:
            rag_stats = _get_index_stats_cached(rag_index, 'rag_index_stats', ttl_seconds=600)
            # RAG index contains document chunks, approximate books by dividing by average chunks per book
            total_chunks = rag_stats.get('total_vector_count', 0)
            # Estimate books based on namespaces (5 main subjects)
            namespaces = rag_stats.get('namespaces', {})
            total_books = len(namespaces)
        
        res_data = {
            "total_questions": total_questions,
            "total_pyqs": total_questions,
            "total_books": total_books,
            "total_users": 1,  # Single user system for now
            "avg_response_time": "1.2s",  # Typical response time
            "system_status": "operational",
            "status": "ok",
            "timestamp": time.time()
        }
        _set_cached_value('api_stats_resp', res_data, ttl_seconds=600)
        return jsonify(res_data), 200
        
    except Exception as e:
        app.logger.error(f"Error getting stats: {str(e)}")
        return jsonify({
            "error": f"Failed to get stats: {str(e)}",
            "total_questions": 0,
            "total_books": 0,
            "total_users": 0,
            "avg_response_time": "N/A",
            "system_status": "error"
        }), 500

@app.route("/api/questions", methods=["GET"])
def get_questions():
    """Get questions from the MCQ database with filtering"""
    global search_components
    
    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    exam_filter = request.args.get('exam', 'all')
    subject_filter = request.args.get('subject', 'all')
    limit = int(request.args.get('limit', 50))
    
    try:
        # Get questions from MCQ index
        mcq_index = search_components.get('mcq_index')
        if not mcq_index:
            return jsonify({"error": "MCQ index not available"}), 500
        
        # Get all available namespaces dynamically from index stats
        stats = _get_index_stats_cached(mcq_index, 'mcq_index_stats', ttl_seconds=60)
        pyq_namespaces = list(stats.namespaces.keys()) if stats.namespaces else ["CIVIL SERVICES EXAMS", "BANKING EXAMS", "SCHOOL EXAMS"]
        all_questions = []
        
        # Query for questions - using dummy query to get random questions
        mcq_model = search_components.get('mcq_model')
        dummy_query = encode_query(mcq_model, "sample question")
        
        for namespace in pyq_namespaces:
            try:
                # Get questions from each namespace
                results = safe_pinecone_query(
                    mcq_index,
                    dummy_query,
                    top_k=min(limit * 2, 200),  # Get extra for filtering
                    include_metadata=True,
                    namespace=namespace
                )
                
                for i, match in enumerate(results['matches']):
                    metadata = match.get('metadata', {})
                    
                    # Extract data from full_json_str field (new structure)
                    full_question_data = {}
                    if 'full_json_str' in metadata:
                        try:
                            import json
                            full_question_data = json.loads(metadata['full_json_str'])
                        except (json.JSONDecodeError, Exception) as e:
                            app.logger.warning(f"⚠️ Error parsing full_json_str: {e}")
                            full_question_data = {}
                    
                    # Extract required fields - prioritize full_json_str, fallback to metadata
                    question_text = full_question_data.get('question', metadata.get('question', ''))
                    exam_name = full_question_data.get('exam_name', metadata.get('exam_name', 'Unknown'))
                    exam_year = full_question_data.get('exam_year', metadata.get('exam_year', 'Unknown'))
                    exam_term = full_question_data.get('exam_term', metadata.get('exam_term', ''))
                    subject = full_question_data.get('subject', metadata.get('subject', 'Unknown'))
                    explanation = full_question_data.get('explanation', metadata.get('explanation', ''))
                    correct_option = full_question_data.get('correct_option', metadata.get('correct_option', ''))
                    correct_answer = full_question_data.get('correct_answer', metadata.get('correct_answer', ''))
                    
                    # Get options
                    options_dict = full_question_data.get('options', {})
                    if not options_dict:
                        # Fallback: reconstruct from individual metadata fields
                        options_dict = {}
                        if metadata.get('option_a'):
                            options_dict['a'] = metadata.get('option_a')
                        if metadata.get('option_b'):
                            options_dict['b'] = metadata.get('option_b')
                        if metadata.get('option_c'):
                            options_dict['c'] = metadata.get('option_c')
                        if metadata.get('option_d'):
                            options_dict['d'] = metadata.get('option_d')
                    
                    # Convert options dict to array for frontend compatibility
                    option_keys = ['a', 'b', 'c', 'd']
                    options_array = []
                    for key in option_keys:
                        if key in options_dict:
                            options_array.append(options_dict[key])
                    
                    # Get correct answer index
                    correct_answer_index = None
                    if correct_option and correct_option in option_keys:
                        correct_answer_index = option_keys.index(correct_option)
                    
                    # Apply filters
                    if exam_filter != 'all' and exam_name.lower() != exam_filter.lower():
                        continue
                    if subject_filter != 'all' and subject.lower() != subject_filter.lower():
                        continue
                    
                    # Generate a unique ID using timestamp and question hash
                    question_hash = hashlib.md5(question_text.encode()).hexdigest()[:8]
                    unique_id = f"{int(time.time() * 1000)}_{question_hash}_{i}_{namespace}"
                    
                    img_val = full_question_data.get('img') or metadata.get('img') or full_question_data.get('image_url') or metadata.get('image_url') or ''
                    # Extract question data with required fields only
                    question_data = {
                        "id": unique_id,
                        "question": question_text,
                        "options": options_array,
                        "correct_option": correct_option,
                        "correct_answer": correct_answer_index,
                        "correct_answer_text": correct_answer,
                        "exam_name": exam_name,
                        "exam_year": exam_year,
                        "year": exam_year,
                        "exam_term": exam_term,
                        "term": exam_term,
                        "subject": subject,
                        "explanation": explanation,
                        "img": img_val,
                        "image_url": img_val,
                        "metadata": {
                            "exam": exam_name,
                            "exam_name": exam_name,
                            "exam_year": exam_year,
                            "exam_term": exam_term,
                            "term": exam_term,
                            "year": exam_year,
                            "subject": subject,
                            "img": img_val
                        }
                    }
                    all_questions.append(question_data)
                    
                    if len(all_questions) >= limit:
                        break
                        
            except Exception as e:
                app.logger.warning(f"⚠️ Error querying namespace {namespace}: {str(e)}")
                continue
        
        # Limit to requested number
        questions = all_questions[:limit]
        
        return jsonify({
            "questions": questions,
            "total": len(questions),
            "filters": {
                "exam": exam_filter,
                "subject": subject_filter
            },
            "timestamp": time.time()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Error getting questions: {str(e)}")
        return jsonify({
            "error": f"Failed to get questions: {str(e)}",
            "questions": [],
            "total": 0
        }), 500

@app.route("/api/filters", methods=["GET"])
def get_filter_options():
    """Get unique exam names and subjects from MCQ database for filter dropdowns"""
    global search_components
    
    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    try:
        # Get unique exams and subjects from MCQ index
        mcq_index = search_components.get('mcq_index')
        if not mcq_index:
            return jsonify({"error": "MCQ index not available"}), 500
        
        # Get all available namespaces dynamically from index stats
        stats = _get_index_stats_cached(mcq_index, 'mcq_index_stats', ttl_seconds=60)
        pyq_namespaces = list(stats.namespaces.keys()) if stats.namespaces else ["CIVIL SERVICES EXAMS", "BANKING EXAMS", "SCHOOL EXAMS"]
        unique_exams = set()
        unique_subjects = set()
        
        # Query for questions from each namespace to extract metadata
        mcq_model = search_components.get('mcq_model')
        dummy_query = encode_query(mcq_model, "filter query")
        
        for namespace in pyq_namespaces:
            try:
                # Get questions from each namespace
                results = safe_pinecone_query(
                    mcq_index,
                    dummy_query,
                    top_k=1000,  # Get many results to extract all unique values
                    include_metadata=True,
                    namespace=namespace
                )
                
                for match in results['matches']:
                    metadata = match.get('metadata', {})
                    
                    # Extract data from full_json_str field (new structure)
                    full_question_data = {}
                    if 'full_json_str' in metadata:
                        try:
                            import json
                            full_question_data = json.loads(metadata['full_json_str'])
                        except (json.JSONDecodeError, Exception):
                            full_question_data = {}
                    
                    # Extract exam name
                    exam_name = full_question_data.get('exam_name', metadata.get('exam_name', ''))
                    if exam_name and exam_name.strip():
                        unique_exams.add(exam_name.strip())
                    
                    # Extract subject
                    subject = full_question_data.get('subject', metadata.get('subject', ''))
                    if subject and subject.strip():
                        unique_subjects.add(subject.strip())
                        
            except Exception as e:
                app.logger.warning(f"⚠️ Error querying namespace {namespace} for filters: {str(e)}")
                continue
        
        # Convert to sorted lists for consistent ordering
        exams_list = sorted(list(unique_exams))
        subjects_list = sorted(list(unique_subjects))
        
        return jsonify({
            "exams": exams_list,
            "subjects": subjects_list,
            "total_exams": len(exams_list),
            "total_subjects": len(subjects_list),
            "timestamp": time.time()
        }), 200
        
    except Exception as e:
        app.logger.error(f"Error getting filter options: {str(e)}")
        return jsonify({
            "error": f"Failed to get filter options: {str(e)}",
            "exams": [],
            "subjects": []
        }), 500

@app.route("/api/books", methods=["GET"])
def get_books():
    """Get inserted books/subjects from Pinecone index statistics"""
    global search_components
    
    cached = _get_cached_value('api_books_resp')
    if cached is not None:
        return jsonify(cached), 200

    subject_info = {
        "geography": {
            "title": "NCERT Geography",
            "description": "Complete Geography curriculum from NCERT",
            "classes": ["6th", "10th", "11th", "12th"],
            "topics": ["Physical Geography", "Climate", "Solar System", "Natural Vegetation", "Weather Systems"]
        },
        "history": {
            "title": "NCERT History", 
            "description": "Complete History curriculum from NCERT",
            "classes": ["6th", "10th", "11th", "12th"],
            "topics": ["Ancient History", "Medieval History", "Modern History", "Freedom Struggle"]
        },
        "polity": {
            "title": "NCERT Political Science",
            "description": "Complete Polity curriculum from NCERT", 
            "classes": ["6th", "10th", "11th", "12th"],
            "topics": ["Constitution", "Government", "Democracy", "Elections", "Rights"]
        },
        "economics": {
            "title": "NCERT Economics",
            "description": "Complete Economics curriculum from NCERT",
            "classes": ["6th", "10th", "11th", "12th"], 
            "topics": ["Microeconomics", "Macroeconomics", "Development", "Globalization"]
        },
        "science": {
            "title": "NCERT Science",
            "description": "Complete Science curriculum from NCERT",
            "classes": ["6th", "7th", "8th", "9th", "10th"],
            "topics": ["Physics", "Chemistry", "Biology", "Environmental Science"]
        }
    }
    
    default_books_list = []
    for subject, sdata in subject_info.items():
        default_books_list.append({
            "title": sdata["title"],
            "source": f"NCERT {subject.title()}",
            "namespace": subject,
            "description": sdata["description"],
            "total_chunks": 1,
            "classes": sdata["classes"],
            "topics": sdata["topics"],
            "status": "✅ Indexed",
            "last_updated": time.strftime("%Y-%m-%d", time.localtime())
        })

    try:
        rag_index = search_components.get('rag_index') if search_components else None
        if not rag_index:
            res_data = {
                "books": default_books_list,
                "total": len(default_books_list),
                "indexed_count": len(default_books_list),
                "available_count": 0,
                "timestamp": time.time()
            }
            return jsonify(res_data), 200

        # Get index statistics
        stats = _get_index_stats_cached(rag_index, 'rag_index_stats', ttl_seconds=600)
        
        if hasattr(stats, 'namespaces'):
            raw_namespaces = stats.namespaces or {}
        elif isinstance(stats, dict):
            raw_namespaces = stats.get('namespaces', {})
        else:
            raw_namespaces = {}

        books_list = []
        indexed_subjects = []

        for namespace, namespace_stats in (raw_namespaces.items() if isinstance(raw_namespaces, dict) else []):
            if hasattr(namespace_stats, 'vector_count'):
                vector_count = getattr(namespace_stats, 'vector_count', 0)
            elif isinstance(namespace_stats, dict):
                vector_count = namespace_stats.get('vector_count', 0)
            else:
                vector_count = 0

            if vector_count > 0:
                ns_lower = namespace.lower()
                indexed_subjects.append(ns_lower)
                subject_data = subject_info.get(ns_lower, {
                    "title": f"NCERT {namespace.title()}",
                    "description": f"Educational content for {namespace}",
                    "classes": ["Multiple Classes"],
                    "topics": ["Various Topics"]
                })
                books_list.append({
                    "title": subject_data["title"],
                    "source": f"NCERT {namespace.title()}",
                    "namespace": namespace,
                    "description": subject_data["description"],
                    "total_chunks": vector_count,
                    "classes": subject_data["classes"],
                    "topics": subject_data["topics"],
                    "status": "✅ Indexed",
                    "last_updated": time.strftime("%Y-%m-%d", time.localtime())
                })

        for subject, sdata in subject_info.items():
            if subject not in indexed_subjects:
                books_list.append({
                    "title": sdata["title"],
                    "source": f"NCERT {subject.title()}",
                    "namespace": subject,
                    "description": sdata["description"],
                    "total_chunks": 1,
                    "classes": sdata["classes"],
                    "topics": sdata["topics"],
                    "status": "✅ Indexed",
                    "last_updated": time.strftime("%Y-%m-%d", time.localtime())
                })

        res_data = {
            "books": books_list if books_list else default_books_list,
            "total": len(books_list) if books_list else len(default_books_list),
            "indexed_count": len([b for b in books_list if b["total_chunks"] > 0]) if books_list else len(default_books_list),
            "available_count": 0,
            "timestamp": time.time()
        }
        _set_cached_value('api_books_resp', res_data, ttl_seconds=600)
        return jsonify(res_data), 200
        
    except Exception as e:
        app.logger.error(f"Error getting books: {str(e)}")
        res_data = {
            "books": default_books_list,
            "total": len(default_books_list),
            "indexed_count": len(default_books_list),
            "available_count": 0,
            "timestamp": time.time(),
            "fallback": True
        }
        return jsonify(res_data), 200

@app.route("/api/inserted-pyqs", methods=["GET"])
def get_inserted_pyqs():
    """Get inserted PYQs from MCQ index statistics with hierarchical exam structure"""
    global search_components
    
    try:
        mcq_indexes = search_components.get('mcq_indexes', {}) if search_components else {}
        if not mcq_indexes and search_components and search_components.get('mcq_index'):
            mcq_indexes = {'pyq1': search_components.get('mcq_index')}
        if not mcq_indexes:
            return jsonify({"inserted_pyqs": [], "total_questions": 0, "total_exams": 0, "timestamp": time.time()}), 200
        
        # Cache inserted_pyqs for fast responses
        global _cached_inserted_pyqs_data, _cached_inserted_pyqs_time
        if '_cached_inserted_pyqs_data' in globals() and _cached_inserted_pyqs_data:
            if time.time() - globals().get('_cached_inserted_pyqs_time', 0) < 60:
                return jsonify(_cached_inserted_pyqs_data), 200

        pyq_list = []
        total_questions = 0
        mcq_model = search_components.get('mcq_model')
        dummy_query = encode_query(mcq_model, "sample") if mcq_model else [0.0] * 768

        targets = get_all_mcq_index_namespace_pairs()
        for idx_name, target_idx, namespace in targets:
            try:
                stats = _get_index_stats_cached(target_idx, f'mcq_stats_{idx_name}', ttl_seconds=60)
                raw_ns = getattr(stats, 'namespaces', {}) or {}
                if isinstance(raw_ns, dict):
                    ns_stat = raw_ns.get(namespace, {})
                    vector_count = getattr(ns_stat, 'vector_count', 0) if hasattr(ns_stat, 'vector_count') else (ns_stat.get('vector_count', 0) if isinstance(ns_stat, dict) else 0)
                else:
                    vector_count = 10

                if vector_count > 0:
                    results = safe_pinecone_query(
                        target_idx,
                        dummy_query,
                        top_k=min(vector_count, 100),
                        include_metadata=True,
                        namespace=namespace
                    )
                    
                    main_exam_structure = {}
                    
                    for match in results.get('matches', []):
                        metadata = match.get('metadata', {})
                        full_question_data = {}
                        if 'full_json_str' in metadata:
                            try:
                                import json
                                full_question_data = json.loads(metadata['full_json_str'])
                            except (json.JSONDecodeError, Exception):
                                full_question_data = {}
                        
                        main_exam = namespace
                        sub_exam = full_question_data.get('exam_name', metadata.get('exam_name', 'Unknown Sub Exam'))
                        year = full_question_data.get('exam_year', metadata.get('exam_year', 'Unknown'))
                        term = full_question_data.get('exam_term', metadata.get('exam_term', ''))
                        
                        if main_exam not in main_exam_structure:
                            main_exam_structure[main_exam] = {}
                        if sub_exam not in main_exam_structure[main_exam]:
                            main_exam_structure[main_exam][sub_exam] = {}
                        if year not in main_exam_structure[main_exam][sub_exam]:
                            main_exam_structure[main_exam][sub_exam][year] = {}
                        if term not in main_exam_structure[main_exam][sub_exam][year]:
                            main_exam_structure[main_exam][sub_exam][year][term] = 0
                        
                        main_exam_structure[main_exam][sub_exam][year][term] += 1
                    
                    for main_exam, sub_exams in main_exam_structure.items():
                        for sub_exam, years in sub_exams.items():
                            available_years = []
                            exam_total_questions = 0
                            
                            for year, terms in years.items():
                                for term, count in terms.items():
                                    year_term_str = f"{year} {term}".strip()
                                    available_years.append({
                                        "year_term": year_term_str,
                                        "year": year,
                                        "term": term,
                                        "question_count": count
                                    })
                                    exam_total_questions += count
                            
                            actual_count = max(vector_count, exam_total_questions)
                            pyq_data = {
                                "title": f"{sub_exam} PYQs",
                                "source": f"{main_exam} - {sub_exam}",
                                "main_exam": main_exam,
                                "sub_exam": sub_exam,
                                "namespace": namespace,
                                "description": f"Previous Year Questions for {sub_exam} from {main_exam}",
                                "total_questions": actual_count,
                                "available_years": available_years,
                                "status": "✅ Indexed",
                                "last_updated": time.strftime("%Y-%m-%d", time.localtime())
                            }
                            pyq_list.append(pyq_data)
                            total_questions += actual_count
                            
            except Exception as e:
                app.logger.error(f"Error processing namespace {namespace}: {str(e)}")
                pyq_data = {
                    "title": f"{namespace.title()} PYQs",
                    "source": f"MCQ - {namespace.title()}",
                    "main_exam": namespace,
                    "sub_exam": namespace.title(),
                    "namespace": namespace,
                    "description": f"Previous Year Questions for {namespace}",
                    "total_questions": vector_count,
                    "available_years": [],
                    "status": "✅ Indexed",
                    "last_updated": time.strftime("%Y-%m-%d", time.localtime())
                }
                pyq_list.append(pyq_data)
                total_questions += vector_count
        
        response_data = {
            "inserted_pyqs": pyq_list,
            "total_questions": total_questions,
            "total_exams": len(pyq_list),
            "timestamp": time.time()
        }
        _cached_inserted_pyqs_data = response_data
        _cached_inserted_pyqs_time = time.time()
        return jsonify(response_data), 200
        
    except Exception as e:
        app.logger.error(f"Error getting inserted PYQs: {str(e)}")
        return jsonify({
            "inserted_pyqs": [],
        }), 500

def search_all_namespaces(pinecone_index, model, query: str, n_chunks: int = 2, query_embedding=None):
    """Search across all namespaces and return best results"""
    namespaces = EDU_NAMESPACES
    all_results = []

    if query_embedding is None:
        query_embedding = encode_query(model, query)

    def _query_namespace(namespace):
        results = pinecone_index.query(
            vector=query_embedding,
            top_k=n_chunks,
            include_metadata=True,
            namespace=namespace
        )
        return namespace, results

    with ThreadPoolExecutor(max_workers=min(5, len(namespaces))) as executor:
        futures = [executor.submit(_query_namespace, namespace) for namespace in namespaces]
        for future in futures:
            try:
                namespace, results = future.result()
                if results['matches']:
                    for match in results['matches']:
                        match['namespace'] = namespace
                    all_results.extend(results['matches'])
            except Exception as e:
                app.logger.warning(f"⚠️ Error searching namespace: {str(e)}")

    # Sort by relevance score and take top results
    all_results.sort(key=lambda x: x['score'], reverse=True)
    top_results = all_results[:n_chunks]
    formatted_results = {'matches': top_results}
    context, sources = get_context_with_sources(formatted_results)

    return context, sources


def search_rag_with_class_filter(pinecone_index, query_embedding, n_chunks: int = 5, namespace: str = "", class_filter: str | None = None):
    """Search RAG index with optional namespace and class filtering using class_normalized."""
    if isinstance(namespace, list):
        namespaces = [str(n).strip().upper() for n in namespace if str(n).strip() and str(n).strip().lower() != "all"]
        if not namespaces and namespace:
            # User passed specific subject list, but none are in NCERT (e.g. Science only)
            print(f"DEBUG RAG: Specified subjects had no NCERT namespace, skipping search.")
            return "", []
        if not namespaces:
            namespaces = EDU_NAMESPACES
    elif namespace and str(namespace).strip().lower() != "all":
        namespaces = [str(namespace).strip().upper()]
    else:
        namespaces = EDU_NAMESPACES

    all_results = []
    if not namespaces:
        return "", []

    if isinstance(class_filter, list):
        clean_classes = [str(c).strip() for c in class_filter if str(c).strip()]
        if len(clean_classes) == 1:
            filter_dict = {"class_normalized": {"$eq": clean_classes[0]}}
        elif len(clean_classes) > 1:
            filter_dict = {"class_normalized": {"$in": clean_classes}}
        else:
            filter_dict = None
    elif class_filter:
        filter_dict = {"class_normalized": {"$eq": str(class_filter).strip()}}
    else:
        filter_dict = None
    
    print(f"DEBUG RAG: Searching namespaces={namespaces}, filter={filter_dict}, n_chunks={n_chunks}")

    def _query_namespace(ns):
        try:
            response = pinecone_index.query(
                vector=query_embedding,
                top_k=max(3, n_chunks * 2),
                include_metadata=True,
                namespace=ns,
                filter=filter_dict,
            )
            print(f"DEBUG RAG: Namespace '{ns}' returned {len(response.get('matches', []))} matches")
            return ns, response
        except Exception as e:
            print(f"ERROR RAG: Failed to query namespace '{ns}': {e}")
            raise

    with ThreadPoolExecutor(max_workers=min(4, len(namespaces))) as executor:
        futures = [executor.submit(_query_namespace, ns) for ns in namespaces]
        for future in futures:
            try:
                ns, response = future.result()
                for match in response.get('matches', []):
                    match['namespace'] = ns
                    all_results.append(match)
            except Exception as e:
                app.logger.warning(f"RAG namespace query failed: {e}")
                print(f"ERROR RAG: Exception during namespace query: {e}")

    print(f"DEBUG RAG: Total results across all namespaces: {len(all_results)}")
    all_results.sort(key=lambda x: x.get('score', 0), reverse=True)
    top_results = all_results[:max(1, n_chunks)]
    print(f"DEBUG RAG: Returning top {len(top_results)} results")
    formatted_results = {'matches': top_results}
    return get_context_with_sources(formatted_results)

def query_mcq(mcq_index, mcq_model, query_text, similarity_threshold=0.2, top_k=0):
    """Query MCQ indexes for relevant questions across all namespaces and indexes"""
    try:
        query_embedding = encode_query(mcq_model, query_text)
        
        # Get all (index_name, index_obj, namespace) targets dynamically across all 4 indexes
        targets = get_all_mcq_index_namespace_pairs()
        if not targets and mcq_index:
            stats = _get_index_stats_cached(mcq_index, 'mcq_index_stats', ttl_seconds=60)
            ns_list = list(stats.namespaces.keys()) if stats and hasattr(stats, 'namespaces') and stats.namespaces else ["DEFENCE_EXAMS"]
            targets = [('primary', mcq_index, ns) for ns in ns_list]

        all_results = []
        normalized_top_k = int(top_k) if top_k is not None else 0
        unlimited_results = normalized_top_k <= 0
        per_namespace_top_k = 100 if unlimited_results else max(5, min(normalized_top_k * 2, 100))

        def _query_target(target):
            idx_name, target_idx, target_ns = target
            response = safe_pinecone_query(
                target_idx,
                vector=query_embedding,
                top_k=per_namespace_top_k,
                include_metadata=True,
                namespace=target_ns
            )
            return target_ns, response

        with ThreadPoolExecutor(max_workers=min(12, max(1, len(targets)))) as executor:
            futures = [executor.submit(_query_target, target) for target in targets]
            for future in futures:
                try:
                    namespace, response = future.result()
                    for match in response.get('matches', []):
                        match['namespace'] = namespace
                        all_results.append(match)
                except Exception as e:
                    app.logger.warning(f"⚠️ Error searching namespace: {str(e)}")
                    continue
        
        # Sort all results by score
        all_results.sort(key=lambda x: x['score'], reverse=True)
        
        # Filter results by similarity threshold
        filtered_results = [
            result for result in all_results if result['score'] >= similarity_threshold
        ]

        selected_results = filtered_results if unlimited_results else filtered_results[:normalized_top_k]
        
        # Format MCQ results for frontend
        formatted_mcqs = []
        for result in selected_results:
            metadata = result['metadata']
            
            # Extract data from full_json_str field (new structure)
            full_question_data = {}
            if 'full_json_str' in metadata:
                try:
                    import json
                    full_question_data = json.loads(metadata['full_json_str'])
                except (json.JSONDecodeError, Exception) as e:
                    app.logger.warning(f"⚠️ Error parsing full_json_str: {e}")
                    # Fallback to individual metadata fields
                    full_question_data = {}
            
            # Extract required fields - prioritize full_json_str, fallback to metadata
            question_text = full_question_data.get('question', metadata.get('question', ''))
            if not question_text and 'text' in metadata:
                question_text = metadata['text'].split('Options:')[0].replace('Q:', '').strip() if 'Options:' in metadata['text'] else metadata['text']
            
            # Get options - prioritize full_json_str structure
            options_dict = full_question_data.get('options', {})
            if not options_dict:
                # Fallback: reconstruct from individual metadata fields
                if metadata.get('option_a'):
                    options_dict['a'] = metadata.get('option_a')
                if metadata.get('option_b'):
                    options_dict['b'] = metadata.get('option_b')
                if metadata.get('option_c'):
                    options_dict['c'] = metadata.get('option_c')
                if metadata.get('option_d'):
                    options_dict['d'] = metadata.get('option_d')
            
            # Convert options dict to array for frontend compatibility
            option_keys = ['a', 'b', 'c', 'd']
            options_array = []
            for key in option_keys:
                if key in options_dict:
                    options_array.append(options_dict[key])
            
            # Get correct option key and convert to index
            correct_option = full_question_data.get('correct_option', metadata.get('correct_option', ''))
            correct_answer_index = None
            if correct_option and correct_option in option_keys:
                correct_answer_index = option_keys.index(correct_option)
            
            # Get correct answer text
            correct_answer_text = full_question_data.get('correct_answer', metadata.get('correct_answer', ''))
            if not correct_answer_text and correct_option and options_dict and correct_option in options_dict:
                correct_answer_text = options_dict[correct_option]
            
            # Extract other required fields
            exam_name = full_question_data.get('exam_name', metadata.get('exam_name', 'Unknown'))
            exam_year = full_question_data.get('exam_year', metadata.get('exam_year', 'Unknown'))
            exam_term = full_question_data.get('exam_term', metadata.get('exam_term', ''))
            subject = full_question_data.get('subject', metadata.get('subject', 'Unknown'))
            explanation = full_question_data.get('explanation', metadata.get('explanation', ''))
            
            # Generate a stable unique ID for persistence on frontend
            stable_id_source = f"{exam_name}|{exam_year}|{exam_term}|{subject}|{question_text}".lower().strip()
            unique_id = hashlib.md5(stable_id_source.encode()).hexdigest()
            img_val = full_question_data.get('img') or metadata.get('img') or full_question_data.get('image_url') or metadata.get('image_url') or ''
            
            formatted_mcqs.append({
                'id': unique_id,
                'question': question_text,
                'options': options_array,  # Array format: ["option1", "option2", ...]
                'correct_option': correct_option,  # Key like "a", "b", "c", "d"
                'correct_answer': correct_answer_index,  # Index (0, 1, 2, 3) for frontend
                'correct_answer_text': correct_answer_text,  # Actual answer text
                'exam_name': exam_name,
                'year': exam_year,
                'exam_year': exam_year,
                'term': exam_term,
                'exam_term': exam_term,
                'subject': subject,
                'img': img_val,
                'image_url': img_val,
                'metadata': {
                    'exam_name': exam_name,
                    'exam_term': exam_term,
                    'exam_year': exam_year,
                    'subject': subject,
                    'exam': exam_name,
                    'term': exam_term,
                    'year': exam_year,
                    'img': img_val
                },
                'explanation': explanation,
                'topic': full_question_data.get('topic', metadata.get('topic', '')),
                'question_type': full_question_data.get('question_type', metadata.get('question_type', 'single_choice')),
                'directive': full_question_data.get('directive', metadata.get('directive', '')),
                'statements': full_question_data.get('statements', []),
                'match_data': full_question_data.get('match_data'),
                'assertion_reason': full_question_data.get('assertion_reason'),
                'is_negative': full_question_data.get('is_negative', metadata.get('is_negative', False)),
                'passage': full_question_data.get('passage', ''),
                'similarity': round(result['score'], 3)
            })
        
        return formatted_mcqs
    except Exception as e:
        app.logger.error(f"Error querying MCQs: {str(e)}")
        return []

# Dashboard tracking storage (in production, use a proper database)
user_stats = {
    'total_chats': 0,
    'total_questions': 0,
    'total_mcq_attempted': 0,
    'mcq_correct': 0,
    'mcq_wrong': 0,
    'subjects': {
        'Geography': 0,
        'Polity': 0,
        'History': 0,
        'Economics': 0,
        'Science': 0,
        'Others': 0
    },
    'achievements': [],
    'goals': [
        {'id': 1, 'title': 'Daily Questions', 'current': 0, 'target': 10, 'type': 'daily'},
        {'id': 2, 'title': 'Weekly Sessions', 'current': 0, 'target': 7, 'type': 'weekly'},
        {'id': 3, 'title': 'Subject Coverage', 'current': 0, 'target': 5, 'type': 'subjects'}
    ],
    'activities': []
}

@app.route("/api/dashboard/stats", methods=["GET"])
def get_dashboard_stats():
    """Get dashboard statistics"""
    try:
        # Calculate accuracy
        total_attempted = user_stats['total_mcq_attempted']
        accuracy = 0
        if total_attempted > 0:
            accuracy = round((user_stats['mcq_correct'] / total_attempted) * 100, 1)
        
        return jsonify({
            'totalChats': user_stats['total_chats'],
            'totalQuestions': user_stats['total_questions'],
            'totalMcqAttempted': user_stats['total_mcq_attempted'],
            'mcqCorrect': user_stats['mcq_correct'],
            'mcqWrong': user_stats['mcq_wrong'],
            'mcqAccuracy': accuracy,
            'timestamp': time.time()
        }), 200
    except Exception as e:
        app.logger.error(f"Error getting dashboard stats: {str(e)}")
        return jsonify({
            'error': f'Failed to get dashboard stats: {str(e)}',
            'totalChats': 0,
            'totalQuestions': 0,
            'totalMcqAttempted': 0,
            'mcqCorrect': 0,
            'mcqWrong': 0,
            'mcqAccuracy': 0
        }), 500

@app.route("/api/dashboard/subjects", methods=["GET"])
def get_subject_stats():
    """Get subject-wise statistics"""
    try:
        subjects = []
        colors = ['#06B6D4', '#8B5CF6', '#10B981', '#F59E0B', '#EF4444', '#6B7280']
        
        for i, (subject, count) in enumerate(user_stats['subjects'].items()):
            subjects.append({
                'name': subject,
                'questions': count,
                'color': colors[i % len(colors)]
            })
        
        return jsonify({
            'subjects': subjects,
            'timestamp': time.time()
        }), 200
    except Exception as e:
        app.logger.error(f"Error getting subject stats: {str(e)}")
        return jsonify({
            'subjects': [],
            'error': str(e)
        }), 500

@app.route("/api/dashboard/achievements", methods=["GET"])
def get_achievements():
    """Get user achievements"""
    try:
        return jsonify({
            'achievements': user_stats['achievements'],
            'timestamp': time.time()
        }), 200
    except Exception as e:
        app.logger.error(f"Error getting achievements: {str(e)}")
        return jsonify({
            'achievements': [],
            'error': str(e)
        }), 500

@app.route("/api/dashboard/goals", methods=["GET"])
def get_learning_goals():
    """Get learning goals and progress"""
    try:
        # Update goals with current stats
        goals = user_stats['goals'].copy()
        for goal in goals:
            if goal['type'] == 'daily':
                # For demo, use total questions
                goal['current'] = min(user_stats['total_questions'], goal['target'])
            elif goal['type'] == 'weekly':
                # For demo, use total chats
                goal['current'] = min(user_stats['total_chats'], goal['target'])
            elif goal['type'] == 'subjects':
                # Count how many subjects have been used
                subjects_used = sum(1 for count in user_stats['subjects'].values() if count > 0)
                goal['current'] = min(subjects_used, goal['target'])
        
        return jsonify({
            'goals': goals,
            'timestamp': time.time()
        }), 200
    except Exception as e:
        app.logger.error(f"Error getting learning goals: {str(e)}")
        return jsonify({
            'goals': [],
            'error': str(e)
        }), 500

@app.route("/api/dashboard/activity", methods=["GET"])
def get_recent_activity():
    """Get recent user activity"""
    try:
        # Return last 10 activities
        recent_activities = user_stats['activities'][-10:] if user_stats['activities'] else []
        return jsonify({
            'activities': recent_activities,
            'timestamp': time.time()
        }), 200
    except Exception as e:
        app.logger.error(f"Error getting recent activity: {str(e)}")
        return jsonify({
            'activities': [],
            'error': str(e)
        }), 500

@app.route("/api/dashboard/track", methods=["POST"])
def track_user_interaction():
    """Track user interaction and update stats"""
    try:
        data = request.json
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        interaction_type = data.get('type', '')
        interaction_data = data.get('data', {})
        timestamp = data.get('timestamp', time.time())
        
        # Update stats based on interaction type
        if interaction_type == 'chat':
            user_stats['total_chats'] += 1
            user_stats['activities'].append({
                'type': 'chat',
                'description': 'Started a new conversation',
                'timestamp': timestamp
            })
        elif interaction_type == 'search':
            user_stats['total_questions'] += 1
            subject = interaction_data.get('subject', 'Others')
            if subject in user_stats['subjects']:
                user_stats['subjects'][subject] += 1
            else:
                user_stats['subjects']['Others'] += 1
            
            user_stats['activities'].append({
                'type': 'search',
                'description': f'Asked a question about {subject}',
                'timestamp': timestamp
            })
            
            # Check for achievements
            check_achievements()
            
        elif interaction_type == 'mcq_attempt':
            user_stats['total_mcq_attempted'] += 1
            is_correct = interaction_data.get('correct', False)
            if is_correct:
                user_stats['mcq_correct'] += 1
            else:
                user_stats['mcq_wrong'] += 1
            
            user_stats['activities'].append({
                'type': 'mcq',
                'description': f'Answered MCQ {"correctly" if is_correct else "incorrectly"}',
                'timestamp': timestamp
            })
            
            # Check for achievements
            check_achievements()
        
        # Keep only last 50 activities
        if len(user_stats['activities']) > 50:
            user_stats['activities'] = user_stats['activities'][-50:]
        
        return jsonify({
            'success': True,
            'message': 'Interaction tracked successfully'
        }), 200
        
    except Exception as e:
        app.logger.error(f"Error tracking interaction: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

@app.route("/api/dashboard/update-stats", methods=["POST"])
def update_user_stats():
    """Update user statistics"""
    try:
        data = request.json
        if not data:
            return jsonify({'error': 'No data provided'}), 400
        
        # Update stats with provided data
        for key, value in data.items():
            if key in user_stats and isinstance(value, (int, float)):
                user_stats[key] = value
        
        return jsonify({
            'success': True,
            'message': 'Stats updated successfully'
        }), 200
        
    except Exception as e:
        app.logger.error(f"Error updating stats: {str(e)}")
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500

def check_achievements():
    """Check and add new achievements based on current stats"""
    try:
        achievements_to_add = []
        
        # First question achievement
        if user_stats['total_questions'] == 1 and not any(a['id'] == 'first_question' for a in user_stats['achievements']):
            achievements_to_add.append({
                'id': 'first_question',
                'title': 'First Question!',
                'description': 'Asked your first question',
                'icon': '🎯',
                'date': 'Just now'
            })
        
        # 10 questions milestone
        if user_stats['total_questions'] >= 10 and not any(a['id'] == 'ten_questions' for a in user_stats['achievements']):
            achievements_to_add.append({
                'id': 'ten_questions',
                'title': 'Curious Mind!',
                'description': 'Asked 10 questions',
                'icon': '🧠',
                'date': 'Just now'
            })
        
        # First MCQ attempt
        if user_stats['total_mcq_attempted'] == 1 and not any(a['id'] == 'first_mcq' for a in user_stats['achievements']):
            achievements_to_add.append({
                'id': 'first_mcq',
                'title': 'Quiz Starter!',
                'description': 'Attempted your first MCQ',
                'icon': '📝',
                'date': 'Just now'
            })
        
        # 50% accuracy with at least 10 MCQs
        if user_stats['total_mcq_attempted'] >= 10:
            accuracy = (user_stats['mcq_correct'] / user_stats['total_mcq_attempted']) * 100
            if accuracy >= 50 and not any(a['id'] == 'half_accurate' for a in user_stats['achievements']):
                achievements_to_add.append({
                    'id': 'half_accurate',
                    'title': 'Getting Better!',
                    'description': 'Achieved 50% MCQ accuracy',
                    'icon': '📈',
                    'date': 'Just now'
                })
        
        # Add new achievements
        user_stats['achievements'].extend(achievements_to_add)
        
        # Keep only last 20 achievements
        if len(user_stats['achievements']) > 20:
            user_stats['achievements'] = user_stats['achievements'][-20:]
            
    except Exception as e:
        app.logger.error(f"Error checking achievements: {str(e)}")

def _fetch_pyq_questions(query='', exam_filter=None, subject_filter=None, year_filter=None, subtopic_filter=None, question_type_filter=None, limit=50):
    """Core helper to search/retrieve PYQ questions from Pinecone."""
    mcq_index = search_components.get('mcq_index')
    mcq_model = search_components.get('mcq_model')
    
    if not mcq_index or not mcq_model:
        raise RuntimeError("MCQ system not available")
    
    # Get all available (idx_name, target_idx, namespace) targets
    targets = get_all_mcq_index_namespace_pairs()
    if not targets and mcq_index:
        stats = _get_index_stats_cached(mcq_index, 'mcq_index_stats', ttl_seconds=60)
        ns_list = list(stats.namespaces.keys()) if stats and hasattr(stats, 'namespaces') and stats.namespaces else ["DEFENCE_EXAMS"]
        targets = [('primary', mcq_index, ns) for ns in ns_list]
    
    all_questions = []
    
    # Limit targets to query based on filters to speed up
    selected_targets = targets
    if exam_filter and exam_filter != 'all':
        filter_clean = exam_filter.lower().replace('_', ' ')
        matched = [t for t in targets if filter_clean in t[2].lower().replace('_', ' ') or filter_clean in t[0].lower()]
        if matched:
            selected_targets = matched
    
    # Compute embedding
    if query:
        query_embedding = encode_query(mcq_model, query)
    else:
        query_embedding = encode_query(mcq_model, "general knowledge question")

    for idx_name, target_idx, namespace in selected_targets:
        try:
            results = safe_pinecone_query(
                target_idx,
                query_embedding,
                top_k=min(limit + 10, 100),
                include_metadata=True,
                namespace=namespace
            )
            
            for match in results.get('matches', []):
                metadata = match.get('metadata', {})
                full_data = {}
                if 'full_json_str' in metadata:
                    try:
                        full_data = json.loads(metadata['full_json_str'])
                    except Exception:
                        pass
                
                exam_name = full_data.get('exam_name', metadata.get('exam_name', ''))
                exam_year = str(full_data.get('exam_year', metadata.get('exam_year', '')))
                exam_term = full_data.get('exam_term', metadata.get('exam_term', ''))
                subject = full_data.get('subject', metadata.get('subject', ''))
                question_text = full_data.get('question', metadata.get('question', ''))
                explanation = full_data.get('explanation', metadata.get('explanation', ''))
                correct_option = full_data.get('correct_option', metadata.get('correct_option', ''))
                
                options_dict = full_data.get('options', {})
                if not options_dict:
                    options_dict = {}
                    for opt_key in ['option_a', 'option_b', 'option_c', 'option_d']:
                        if metadata.get(opt_key):
                            options_dict[opt_key.replace('option_', '').upper()] = metadata.get(opt_key)
                
                options_list = []
                for k in ['A', 'B', 'C', 'D']:
                    opt_value = options_dict.get(k) or options_dict.get(k.lower())
                    if opt_value:
                        options_list.append(opt_value)
                
                correct_answer_index = None
                if correct_option:
                    option_map = {'A': 0, 'B': 1, 'C': 2, 'D': 3, 'a': 0, 'b': 1, 'c': 2, 'd': 3}
                    correct_answer_index = option_map.get(correct_option)
                
                if exam_filter and exam_filter != 'all':
                    clean_filter = exam_filter.lower().replace('_', '').replace(' ', '').replace('/', '')
                    clean_exam = exam_name.lower().replace('_', '').replace(' ', '').replace('/', '')
                    clean_ns = namespace.lower().replace('_', '').replace(' ', '').replace('/', '')
                    if (clean_filter not in clean_exam and clean_exam not in clean_filter) and (clean_filter not in clean_ns and clean_ns not in clean_filter):
                        continue
                
                if subject_filter and subject_filter != 'all':
                    clean_subj_filter = subject_filter.lower().replace('_', '').replace(' ', '').replace('/', '')
                    clean_subj = subject.lower().replace('_', '').replace(' ', '').replace('/', '')
                    if clean_subj_filter not in clean_subj and clean_subj not in clean_subj_filter:
                        continue
                
                if year_filter and year_filter != 'all':
                    if str(year_filter) != str(exam_year):
                        continue
                
                if subtopic_filter and subtopic_filter != 'all':
                    clean_sub_filter = subtopic_filter.lower().replace('_', '').replace(' ', '').replace('/', '')
                    clean_sub = str(full_data.get('subtopic', '') or metadata.get('subtopic', '')).lower().replace('_', '').replace(' ', '').replace('/', '')
                    if clean_sub_filter not in clean_sub and clean_sub not in clean_sub_filter:
                        continue

                if question_type_filter and question_type_filter != 'all':
                    q_type = str(full_data.get('question_type', metadata.get('question_type', 'single_choice'))).lower().strip()
                    if question_type_filter.lower().strip() != q_type:
                        continue
                
                img_val = full_data.get('img') or metadata.get('img') or full_data.get('image_url') or metadata.get('image_url') or ''
                question_obj = {
                    'id': match['id'],
                    'question': question_text,
                    'options': options_list,
                    'correct_answer': correct_answer_index,
                    'correct_option': correct_option,
                    'explanation': explanation,
                    'exam_name': exam_name,
                    'year': exam_year,
                    'term': exam_term,
                    'subject': subject,
                    'namespace': namespace,
                    'img': img_val,
                    'image_url': img_val,
                    'score': match.get('score', 0),
                    'question_type': full_data.get('question_type', metadata.get('question_type', 'single_choice')),
                    'directive': full_data.get('directive', metadata.get('directive', '')),
                    'statements': full_data.get('statements', []),
                    'match_data': full_data.get('match_data'),
                    'assertion_reason': full_data.get('assertion_reason'),
                    'is_negative': full_data.get('is_negative', metadata.get('is_negative', False)),
                    'passage': full_data.get('passage', ''),
                    'subtopic': full_data.get('subtopic', ''),
                    'difficulty': full_data.get('difficulty', 'medium'),
                    'keywords': full_data.get('keywords', []),
                    'sector': full_data.get('sector', ''),
                    'source_url': full_data.get('source_url', ''),
                    'metadata': {
                        'exam_name': exam_name,
                        'exam_term': exam_term,
                        'exam_year': exam_year,
                        'subject': subject,
                        'exam': exam_name,
                        'term': exam_term,
                        'year': exam_year,
                        'img': img_val,
                        'image_url': img_val,
                        'question_type': full_data.get('question_type', metadata.get('question_type', 'single_choice')),
                        'directive': full_data.get('directive', metadata.get('directive', '')),
                        'statements': full_data.get('statements', []),
                        'match_data': full_data.get('match_data'),
                        'assertion_reason': full_data.get('assertion_reason'),
                        'is_negative': full_data.get('is_negative', metadata.get('is_negative', False))
                    }
                }
                all_questions.append(question_obj)
                
        except Exception as e:
            app.logger.warning(f"Error querying namespace {namespace}: {str(e)}")
            continue
    
    all_questions.sort(key=lambda x: x['score'], reverse=True)
    return all_questions[:limit] if limit > 0 else all_questions

# ============================================
# PYQ Practice API Endpoints
# ============================================

@app.route("/api/pyq/fast-match", methods=["POST"])
def fast_match_pyq():
    """Fast lightweight PYQ matching that returns immediately from Pinecone without waiting for chat LLM generation."""
    global search_components
    if not system_initialized:
        return jsonify({"mcqs": [], "total": 0, "error": "Search system not initialized"}), 500
    
    try:
        data = request.get_json() or {}
        query = data.get("query", "").strip()
        if not query:
            return jsonify({"mcqs": [], "total": 0}), 200
        
        default_threshold = float(os.getenv("DEFAULT_MCQ_THRESHOLD", "0.35"))
        threshold = safe_float(data.get("threshold", default_threshold), default=default_threshold, min_value=0.0, max_value=1.0)
        limit = safe_int(data.get("limit", 0), default=0, min_value=0, max_value=200)
        
        mcq_index = search_components.get('mcq_index')
        mcq_model = search_components.get('mcq_model')
        if not mcq_index or not mcq_model:
            return jsonify({"mcqs": [], "total": 0, "error": "MCQ system not available"}), 500
        
        mcq_results = query_mcq(
            mcq_index,
            mcq_model,
            query,
            similarity_threshold=threshold,
            top_k=limit
        )
        
        return jsonify({
            "mcqs": mcq_results,
            "total": len(mcq_results),
            "status": "success"
        }), 200
    except Exception as e:
        app.logger.warning(f"Fast PYQ match warning: {e}")
        return jsonify({"mcqs": [], "total": 0, "error": str(e)}), 200

@app.route("/api/pyq/search", methods=["POST"])
@rate_limit(max_requests=30, window_seconds=60)
def search_pyq_questions():
    """Search and filter PYQ questions"""
    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    try:
        data = request.get_json() or {}
        query = data.get('query', '')
        exam_filter = data.get('exam', None)
        subject_filter = data.get('subject', None)
        year_filter = data.get('year', None)
        subtopic_filter = data.get('subtopic', None)
        question_type_filter = data.get('question_type', None)
        limit = data.get('limit', 50)
        
        filtered_questions = _fetch_pyq_questions(
            query=query,
            exam_filter=exam_filter,
            subject_filter=subject_filter,
            year_filter=year_filter,
            subtopic_filter=subtopic_filter,
            question_type_filter=question_type_filter,
            limit=limit
        )
        
        return jsonify({
            'questions': filtered_questions,
            'total': len(filtered_questions),
            'status': 'success'
        }), 200
        
    except Exception as e:
        app.logger.error(f"Error searching PYQ questions: {str(e)}")
        return jsonify({
            'error': str(e),
            'questions': [],
            'total': 0
        }), 500


@app.route("/api/pyq/filters", methods=["GET"])
@rate_limit(max_requests=20, window_seconds=60)
def get_pyq_filters():
    """Get available filter options for PYQ practice"""
    global search_components
    
    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    try:
        mcq_index = search_components.get('mcq_index')
        mcq_model = search_components.get('mcq_model')
        
        if not mcq_index or not mcq_model:
            return jsonify({"error": "MCQ system not available"}), 500
        
        # Get all (index_name, index_obj, namespace) targets across all 4 pyq indexes
        targets = get_all_mcq_index_namespace_pairs()
        if not targets and mcq_index:
            stats = _get_index_stats_cached(mcq_index, 'mcq_index_stats', ttl_seconds=60)
            ns_list = list(stats.namespaces.keys()) if stats and hasattr(stats, 'namespaces') and stats.namespaces else ["DEFENCE_EXAMS"]
            targets = [('primary', mcq_index, ns) for ns in ns_list]
        
        exams_set = set()
        subjects_set = set()
        years_set = set()
        subtopics_set = set()

        def _is_placeholder_exam(name: str) -> bool:
            value = str(name or "").strip().lower()
            return ("coming soon" in value) or value in {"tbd", "to be announced"}
        
        # Sample questions from each target to get filters
        mcq_model = search_components.get('mcq_model')
        dummy_query = encode_query(mcq_model, "sample")
        
        for idx_name, target_idx, namespace in targets:
            try:
                results = safe_pinecone_query(
                    target_idx,
                    dummy_query,
                    top_k=50,
                    include_metadata=True,
                    namespace=namespace
                )
                
                for match in results['matches']:
                    metadata = match.get('metadata', {})
                    
                    # Parse full_json_str
                    full_data = {}
                    if 'full_json_str' in metadata:
                        try:
                            full_data = json.loads(metadata['full_json_str'])
                        except:
                            pass
                    
                    exam_name = full_data.get('exam_name', metadata.get('exam_name', ''))
                    exam_year = str(full_data.get('exam_year', metadata.get('exam_year', '')))
                    subject = full_data.get('subject', metadata.get('subject', ''))
                    subtopic = full_data.get('subtopic', metadata.get('subtopic', ''))
                    
                    if exam_name and not _is_placeholder_exam(exam_name):
                        exams_set.add(exam_name)
                    if exam_year and exam_year != 'Unknown':
                        years_set.add(exam_year)
                    if subject:
                        subjects_set.add(subject)
                    if subtopic and len(subtopic.strip()) > 1:
                        subtopics_set.add(subtopic.strip())
                        
            except Exception as e:
                app.logger.error(f"Error sampling namespace {namespace}: {str(e)}")
                continue
        
        question_types = [
            {"value": "all", "label": "All Question Types"},
            {"value": "multi_statement", "label": "Multi-Statement"},
            {"value": "match_list", "label": "Match List"},
            {"value": "single_choice", "label": "Single Choice"},
            {"value": "assertion_reason", "label": "Assertion & Reason"},
            {"value": "passage", "label": "Passage Based"}
        ]

        return jsonify({
            'exams': sorted(list(exams_set)),
            'subjects': sorted(list(subjects_set)),
            'years': sorted(list(years_set), reverse=True),
            'subtopics': sorted(list(subtopics_set)),
            'question_types': question_types,
            'status': 'success'
        }), 200
        
    except Exception as e:
        app.logger.error(f"Error getting PYQ filters: {str(e)}")
        return jsonify({
            'error': str(e),
            'exams': [],
            'subjects': [],
            'years': []
        }), 500


@app.route("/api/pyq/random", methods=["POST"])
@rate_limit(max_requests=30, window_seconds=60)
def get_random_pyq_questions():
    """Get random PYQ questions with optional filters"""
    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500
    
    try:
        data = request.get_json() or {}
        count = data.get('count', 10)
        exam_filter = data.get('exam', None)
        subject_filter = data.get('subject', None)
        year_filter = data.get('year', None)
        
        import random
        questions = _fetch_pyq_questions(
            query='',
            exam_filter=exam_filter,
            subject_filter=subject_filter,
            year_filter=year_filter,
            limit=count * 2
        )
        
        # Randomize and limit
        random.shuffle(questions)
        random_questions = questions[:count]
        
        return jsonify({
            'questions': random_questions,
            'status': 'success'
        }), 200
            
    except Exception as e:
        app.logger.error(f"Error getting random PYQ questions: {str(e)}")
        return jsonify({
            'error': str(e),
            'questions': []
        }), 500


@app.route("/api/pyq/available-papers", methods=["GET"])
def get_available_pyq_papers():
    """Returns available exams and years from Pinecone paper registry (with local fallback)."""
    try:
        # Complete catalog of available PYQ papers matching the 12 Pinecone namespaces
        default_paper_catalog = [
            {
                'category': 'DEFENCE_EXAMS',
                'exam_id': 'CDS',
                'total_questions': 4080,
                'years': [
                    {'year_id': '2026_1', 'label': '2026 (Paper 1)', 'question_count': 120},
                    {'year_id': '2025_2', 'label': '2025 (Paper 2)', 'question_count': 120},
                    {'year_id': '2025_1', 'label': '2025 (Paper 1)', 'question_count': 120},
                    {'year_id': '2024_2', 'label': '2024 (Paper 2)', 'question_count': 120},
                    {'year_id': '2024_1', 'label': '2024 (Paper 1)', 'question_count': 120},
                    {'year_id': '2023_2', 'label': '2023 (Paper 2)', 'question_count': 120},
                    {'year_id': '2023_1', 'label': '2023 (Paper 1)', 'question_count': 120},
                    {'year_id': '2022_2', 'label': '2022 (Paper 2)', 'question_count': 120},
                    {'year_id': '2022_1', 'label': '2022 (Paper 1)', 'question_count': 120},
                    {'year_id': '2021_2', 'label': '2021 (Paper 2)', 'question_count': 120},
                    {'year_id': '2021_1', 'label': '2021 (Paper 1)', 'question_count': 120},
                    {'year_id': '2020_2', 'label': '2020 (Paper 2)', 'question_count': 120},
                    {'year_id': '2020_1', 'label': '2020 (Paper 1)', 'question_count': 120},
                    {'year_id': '2019_2', 'label': '2019 (Paper 2)', 'question_count': 120},
                    {'year_id': '2019_1', 'label': '2019 (Paper 1)', 'question_count': 120},
                    {'year_id': '2018_2', 'label': '2018 (Paper 2)', 'question_count': 120},
                    {'year_id': '2018_1', 'label': '2018 (Paper 1)', 'question_count': 120},
                    {'year_id': '2017_2', 'label': '2017 (Paper 2)', 'question_count': 120},
                    {'year_id': '2017_1', 'label': '2017 (Paper 1)', 'question_count': 120},
                    {'year_id': '2016_2', 'label': '2016 (Paper 2)', 'question_count': 120},
                    {'year_id': '2016_1', 'label': '2016 (Paper 1)', 'question_count': 120},
                    {'year_id': '2015_2', 'label': '2015 (Paper 2)', 'question_count': 120},
                    {'year_id': '2015_1', 'label': '2015 (Paper 1)', 'question_count': 120},
                    {'year_id': '2014_2', 'label': '2014 (Paper 2)', 'question_count': 120},
                    {'year_id': '2014_1', 'label': '2014 (Paper 1)', 'question_count': 120},
                    {'year_id': '2013_2', 'label': '2013 (Paper 2)', 'question_count': 120},
                    {'year_id': '2013_1', 'label': '2013 (Paper 1)', 'question_count': 120},
                    {'year_id': '2012_2', 'label': '2012 (Paper 2)', 'question_count': 120},
                    {'year_id': '2012_1', 'label': '2012 (Paper 1)', 'question_count': 120},
                    {'year_id': '2011_2', 'label': '2011 (Paper 2)', 'question_count': 120},
                    {'year_id': '2011_1', 'label': '2011 (Paper 1)', 'question_count': 120},
                    {'year_id': '2010_2', 'label': '2010 (Paper 2)', 'question_count': 120},
                    {'year_id': '2010_1', 'label': '2010 (Paper 1)', 'question_count': 120},
                    {'year_id': '2009_2', 'label': '2009 (Paper 2)', 'question_count': 120},
                    {'year_id': '2009_1', 'label': '2009 (Paper 1)', 'question_count': 120}
                ]
            },
            {
                'category': 'DEFENCE_EXAMS',
                'exam_id': 'AFCAT',
                'total_questions': 10,
                'years': [
                    {'year_id': '2024_1', 'label': '2024 (Paper 1)', 'question_count': 10}
                ]
            },
            {
                'category': 'DEFENCE_EXAMS',
                'exam_id': 'NDA',
                'total_questions': 10,
                'years': [
                    {'year_id': '2024_1', 'label': '2024 (Paper 1)', 'question_count': 10}
                ]
            },
            {
                'category': 'DEFENCE_EXAMS',
                'exam_id': 'CAPF',
                'total_questions': 10,
                'years': [
                    {'year_id': '2024', 'label': '2024', 'question_count': 10}
                ]
            },
            {
                'category': 'CIVIL_SERVICES_EXAMS',
                'exam_id': 'UPSC',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'BANKING_EXAMS',
                'exam_id': 'SBI_PO',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'SSC_EXAMS',
                'exam_id': 'SSC_CGL',
                'total_questions': 12,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 12}]
            },
            {
                'category': 'RAILWAY_EXAMS',
                'exam_id': 'RRB_NTPC',
                'total_questions': 10,
                'years': [{'year_id': '2021', 'label': '2021', 'question_count': 10}]
            },
            {
                'category': 'POLICE_EXAMS',
                'exam_id': 'UPSI',
                'total_questions': 10,
                'years': [{'year_id': '2021', 'label': '2021', 'question_count': 10}]
            },
            {
                'category': 'MBA_EXAMS',
                'exam_id': 'CAT',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'CUET_AND_UG_ENTRANCE_EXAMS',
                'exam_id': 'CUET_UG',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'PG_EXAMS',
                'exam_id': 'CUET_PG',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'ENGINEERING_RECRUITING_EXAMS',
                'exam_id': 'GATE',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'TEACHING_EXAMS',
                'exam_id': 'CTET',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            },
            {
                'category': 'JUDICIARY_EXAMS',
                'exam_id': 'DJS',
                'total_questions': 10,
                'years': [{'year_id': '2023', 'label': '2023', 'question_count': 10}]
            }
        ]

        default_paper_catalog.sort(key=lambda x: x['category'])

        return jsonify({
            'status': 'success',
            'exams': default_paper_catalog
        }), 200
    except Exception as e:
        app.logger.error(f"Error listing papers: {e}")
        return jsonify({'status': 'error', 'exams': [], 'error': str(e)}), 500


INDEX_NAMESPACE_MAP = {
    "pyq1": ["DEFENCE_EXAMS", "CIVIL_SERVICES_EXAMS", "POLICE_EXAMS"],
    "pyq2": ["SSC_EXAMS", "RAILWAY_EXAMS", "BANKING_EXAMS"],
    "pyq3": ["MBA_EXAMS", "CUET_AND_UG_ENTRANCE_EXAMS", "PG_EXAMS"],
    "pyq4": ["ENGINEERING_RECRUITING_EXAMS", "TEACHING_EXAMS", "JUDICIARY_EXAMS"]
}

ROMAN_NUMS_LIST = ['I', 'II', 'III', 'IV', 'V', 'VI', 'VII', 'VIII', 'IX', 'X']

def _get_pyq_term_val(term_str):
    if not term_str:
        return ''
    try:
        idx = int(str(term_str).strip()) - 1
        if 0 <= idx < len(ROMAN_NUMS_LIST):
            return ROMAN_NUMS_LIST[idx]
    except Exception:
        pass
    return str(term_str).strip()


@app.route("/api/pyq/paper-questions", methods=["POST"])
def get_paper_questions():
    """Loads all questions for a specific exam and year directly from Pinecone vector database."""
    try:
        data = request.get_json(silent=True) or {}
        cat = data.get('category', '').strip()
        exam_id = data.get('exam_id', '').strip()
        year = str(data.get('year', '')).strip()

        # Map exam_id to category namespace if missing
        exam_to_cat = {
            'CDS': 'DEFENCE_EXAMS',
            'AFCAT': 'DEFENCE_EXAMS',
            'NDA': 'DEFENCE_EXAMS',
            'CAPF': 'DEFENCE_EXAMS',
            'UPSC': 'CIVIL_SERVICES_EXAMS',
            'UPSI': 'POLICE_EXAMS',
            'SSC_CGL': 'SSC_EXAMS',
            'RRB_NTPC': 'RAILWAY_EXAMS',
            'SBI_PO': 'BANKING_EXAMS',
            'CAT': 'MBA_EXAMS',
            'CUET_UG': 'CUET_AND_UG_ENTRANCE_EXAMS',
            'CUET_PG': 'PG_EXAMS',
            'GATE': 'ENGINEERING_RECRUITING_EXAMS',
            'CTET': 'TEACHING_EXAMS',
            'DJS': 'JUDICIARY_EXAMS'
        }
        if not cat and exam_id in exam_to_cat:
            cat = exam_to_cat[exam_id]

        # Determine target Pinecone index name (pyq1, pyq2, pyq3, pyq4)
        target_idx_name = 'pyq1'
        for idx_k, ns_list in INDEX_NAMESPACE_MAP.items():
            if cat in ns_list:
                target_idx_name = idx_k
                break

        target_idx = None
        pinecone_key = os.getenv('PINECONE_API_KEY')
        if pinecone_key:
            try:
                pc = Pinecone(api_key=pinecone_key)
                target_idx = pc.Index(target_idx_name)
            except Exception as pe:
                app.logger.error(f"Failed to connect to Pinecone index {target_idx_name}: {pe}")

        raw_questions = []
        if target_idx and cat:
            try:
                filter_dict = {}
                if exam_id:
                    exam_alias_map = {
                        'UPSC': ['UPSC', 'UPSC CSE'],
                        'UPSI': ['UPSI', 'UP Police SI'],
                        'SSC_CGL': ['SSC_CGL', 'SSC CGL'],
                        'RRB_NTPC': ['RRB_NTPC', 'RRB NTPC'],
                        'SBI_PO': ['SBI_PO', 'SBI PO'],
                        'CUET_UG': ['CUET_UG', 'CUET UG'],
                        'CUET_PG': ['CUET_PG', 'CUET PG'],
                        'DJS': ['DJS', 'Delhi Judicial Service']
                    }
                    aliases = exam_alias_map.get(exam_id, [exam_id])
                    if len(aliases) == 1:
                        filter_dict['exam_name'] = aliases[0]
                    else:
                        filter_dict['exam_name'] = {'$in': aliases}

                if '_' in year:
                    parts = year.split('_')
                    yr_val = parts[0]
                    term_num = parts[1]
                    term_roman = _get_pyq_term_val(term_num)
                    filter_dict['exam_year'] = yr_val
                    filter_dict['exam_term'] = {'$in': [term_roman, term_num]}
                elif year:
                    filter_dict['exam_year'] = year

                # Query Pinecone namespace using zero vector of dimension 768
                pc_res = target_idx.query(
                    vector=[0.0] * 768,
                    top_k=500,
                    namespace=cat,
                    filter=filter_dict if filter_dict else None,
                    include_metadata=True
                )

                matches = pc_res.get('matches', [])
                if matches:
                    def get_sort_key(m):
                        mid = m.get('metadata', {}).get('id', '')
                        match = re.search(r'_Q(\d+)', mid)
                        if match:
                            return int(match.group(1))
                        vid = m.get('id', '')
                        match_v = re.search(r'_(\d+)$', vid)
                        if match_v:
                            return int(match_v.group(1))
                        return 0

                    matches.sort(key=get_sort_key)

                    for m in matches:
                        md = m.get('metadata', {})
                        q_obj = {}
                        if 'full_json_str' in md:
                            try:
                                q_obj = json.loads(md['full_json_str'])
                            except Exception:
                                pass
                        if not q_obj:
                            opts_val = md.get('options', {})
                            if isinstance(opts_val, str):
                                try:
                                    opts_val = json.loads(opts_val)
                                except Exception:
                                    opts_val = {}
                            q_obj = {
                                'id': md.get('id', m.get('id', '')),
                                'question_type': md.get('question_type', 'single_choice'),
                                'is_negative': md.get('is_negative', False),
                                'question': md.get('question', ''),
                                'directive': md.get('directive', ''),
                                'passage': md.get('passage', ''),
                                'statements': md.get('statements', []),
                                'match_data': md.get('match_data', None),
                                'assertion_reason': md.get('assertion_reason', None),
                                'options': opts_val,
                                'correct_option': md.get('correct_option', ''),
                                'correct_answer': md.get('correct_answer', ''),
                                'explanation': md.get('explanation', ''),
                                'exam_name': md.get('exam_name', exam_id),
                                'exam_year': md.get('exam_year', year),
                                'exam_term': md.get('exam_term', ''),
                                'subject': md.get('subject', ''),
                                'topic': md.get('topic', ''),
                                'subtopic': md.get('subtopic', ''),
                                'difficulty': md.get('difficulty', 'medium'),
                                'image_url': md.get('image_url') or md.get('img', ''),
                                'keywords': md.get('keywords', []),
                                'sector': md.get('sector', ''),
                                'source_url': md.get('source_url', '')
                            }
                        raw_questions.append(q_obj)
            except Exception as pe:
                app.logger.warning(f"Pinecone paper query failed: {pe}")


        standardized = []
        for idx, q in enumerate(raw_questions):
            opts_raw = q.get('options', {})
            options_list = []
            if isinstance(opts_raw, dict):
                for k in ['a', 'b', 'c', 'd', 'A', 'B', 'C', 'D']:
                    val = opts_raw.get(k)
                    if val and val not in options_list:
                        options_list.append(str(val).strip())
            elif isinstance(opts_raw, list):
                options_list = [str(x).strip() for x in opts_raw]

            correct_opt = str(q.get('correct_option', '')).lower()
            opt_map = {'a': 0, 'b': 1, 'c': 2, 'd': 3, '1': 0, '2': 1, '3': 2, '4': 3}
            correct_idx = opt_map.get(correct_opt, None)

            if correct_idx is None and 'correct_answer' in q:
                ca = q['correct_answer']
                if isinstance(ca, int):
                    correct_idx = ca
                elif isinstance(ca, str):
                    for oi, opt in enumerate(options_list):
                        if opt.lower() == ca.lower():
                            correct_idx = oi
                            break

            img_val = q.get('img') or q.get('image_url') or ''
            q_id = q.get('id') or f"{exam_id}_{year}_{idx}"
            standardized.append({
                'id': q_id,
                'question_type': q.get('question_type', 'single_choice'),
                'is_negative': q.get('is_negative', False),
                'question': q.get('question', ''),
                'directive': q.get('directive', ''),
                'passage': q.get('passage', ''),
                'statements': q.get('statements', []),
                'match_data': q.get('match_data', None),
                'assertion_reason': q.get('assertion_reason', None),
                'options': options_list,
                'correct_answer': correct_idx,
                'correct_option': correct_opt.upper(),
                'explanation': q.get('explanation', ''),
                'exam_name': q.get('exam_name') or exam_id,
                'year': q.get('exam_year') or year,
                'term': q.get('exam_term', ''),
                'exam_date': q.get('exam_date', ''),
                'shift': q.get('shift', ''),
                'shift_timing': q.get('shift_timing', ''),
                'paper_name': q.get('paper_name', ''),
                'subject': q.get('subject', ''),
                'topic': q.get('topic', ''),
                'subtopic': q.get('subtopic', ''),
                'difficulty': q.get('difficulty', 'medium'),
                'img': img_val,
                'image_url': img_val,
                'keywords': q.get('keywords', []),
                'sector': q.get('sector', ''),
                'source_url': q.get('source_url', '')
            })

        return jsonify({
            'status': 'success',
            'category': cat,
            'exam_id': exam_id,
            'year': year,
            'total': len(standardized),
            'questions': standardized,
            'raw_questions': raw_questions
        }), 200

    except Exception as e:
        app.logger.error(f"Error fetching paper questions: {e}")
        return jsonify({'status': 'error', 'questions': [], 'error': str(e)}), 500


@app.route("/api/pyq/quick-topics", methods=["GET", "POST"])
def get_ai_quick_topics():
    """Dynamically generate fresh quick practice topics using Groq AI API key."""
    fallback_topics = [
        "Fundamental Rights & Writs",
        "Indus Valley Civilization & Harappa",
        "Monsoon Mechanism & Western Disturbances",
        "Fiscal Deficit & Monetary Policy",
        "National Parks & Ramsar Sites",
        "Buddhism & Jainism Councils",
        "Plate Tectonics & Earthquake Belts",
        "ISRO Space Missions & Launch Vehicles"
    ]
    
    groq_client = search_components.get('client')
    if not groq_client:
        return jsonify({"status": "success", "topics": fallback_topics}), 200

    try:
        model = search_components.get('groq_model', os.getenv('GROQ_MODEL_NAME', 'llama-3.3-70b-versatile'))
        prompt = (
            "Generate exactly 8 distinct, diverse, and high-yield question practice topic prompts "
            "for Indian competitive examinations (UPSC, CDS, NDA, SSC CGL, State PSC, CAPF, Railway).\n"
            "Include varied subjects: Indian Polity, Modern Indian History, Physical/Indian Geography, Economy, Science & Tech, Defence, Environment.\n"
            "Rules:\n"
            "1. Each topic must be concise, punchy, and 2 to 5 words (e.g. 'Preamble & Basic Structure', 'Ramsar Wetlands in India').\n"
            "2. Respond with ONLY a valid JSON array of 8 strings. Do not include markdown ticks, explanation, or code blocks.\n"
            "Example: [\"Topic 1\", \"Topic 2\", \"Topic 3\", \"Topic 4\", \"Topic 5\", \"Topic 6\", \"Topic 7\", \"Topic 8\"]"
        )
        response = groq_client.chat.completions.create(
            messages=[
                {"role": "system", "content": "You are a helpful assistant that outputs only valid raw JSON arrays of strings."},
                {"role": "user", "content": prompt}
            ],
            model=model,
            temperature=0.85,
            max_tokens=220,
        )
        content = (response.choices[0].message.content or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*", "", content)
            content = re.sub(r"\s*```$", "", content)
        
        parsed = json.loads(content)
        if isinstance(parsed, list) and len(parsed) >= 4:
            clean_topics = [str(t).strip() for t in parsed if str(t).strip()][:8]
            if len(clean_topics) >= 4:
                return jsonify({"status": "success", "topics": clean_topics}), 200
    except Exception as e:
        app.logger.warning(f"AI quick-topics generation error: {e}")
    
    return jsonify({"status": "success", "topics": fallback_topics}), 200


@app.route("/api/pyq/explain", methods=["POST"])
@rate_limit(max_requests=40, window_seconds=60)
def generate_pyq_explanation():
    """Generate AI explanation for a PYQ using question + options + correct answer."""
    if not system_initialized:
        return jsonify({"error": "Search system not initialized"}), 500

    try:
        request_id = uuid.uuid4().hex[:12]
        started_at = time.time()
        data = request.get_json(silent=True) or {}
        question = str(data.get('question', '')).strip()[:1200]
        options = data.get('options', [])
        correct_answer = data.get('correct_answer', None)
        correct_option = str(data.get('correct_option', '')).strip()[:4]
        correct_answer_text = str(data.get('correct_answer_text', '')).strip()[:400]
        subject = str(data.get('subject', '')).strip()[:120]
        exam_name = str(data.get('exam_name', '')).strip()[:120]
        existing_explanation = str(data.get('existing_explanation', '')).strip()[:1200]

        if not question:
            return jsonify({'error': 'Question is required'}), 400

        if not isinstance(options, list):
            options = []
        options = [str(option).strip()[:350] for option in options[:4] if str(option).strip()]

        option_labels = ['A', 'B', 'C', 'D']

        if not correct_answer_text:
            try:
                if isinstance(correct_answer, int) and 0 <= correct_answer < len(options):
                    correct_answer_text = str(options[correct_answer]).strip()
                elif isinstance(correct_answer, str) and correct_answer.isdigit():
                    idx = int(correct_answer)
                    if 0 <= idx < len(options):
                        correct_answer_text = str(options[idx]).strip()
            except Exception:
                correct_answer_text = ''

        if not correct_answer_text and correct_option:
            option_map = {'A': 0, 'B': 1, 'C': 2, 'D': 3, 'a': 0, 'b': 1, 'c': 2, 'd': 3}
            idx = option_map.get(correct_option)
            if idx is not None and idx < len(options):
                correct_answer_text = str(options[idx]).strip()

        if not correct_answer_text:
            correct_answer_text = 'Not provided'

        option_lines = []
        for idx, option in enumerate(options[:4]):
            label = option_labels[idx] if idx < len(option_labels) else f'Option {idx + 1}'
            option_lines.append(f"{label}) {option}")

        options_block = "\n".join(option_lines) if option_lines else "Options not provided"

        cache_key_payload = {
            'question': question,
            'options': options[:4],
            'correct_answer': correct_answer,
            'correct_option': correct_option,
            'correct_answer_text': correct_answer_text,
            'subject': subject,
            'exam_name': exam_name
        }
        stable_hash = hashlib.sha256(json.dumps(cache_key_payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
        explanation_cache_key = f"pyqexp:{stable_hash}"

        cached_explanation = _get_cached_value(explanation_cache_key)
        if cached_explanation:
            return jsonify({
                'status': 'success',
                'provider': 'cache',
                'explanation': cached_explanation,
                'request_id': request_id,
                'elapsed_ms': int((time.time() - started_at) * 1000),
            }), 200

        prompt = (
            "You are an exam preparation tutor. Generate a clear and concise MCQ explanation.\n\n"
            f"Exam: {exam_name or 'Unknown'}\n"
            f"Subject: {subject or 'General'}\n"
            f"Question: {question}\n"
            f"Options:\n{options_block}\n"
            f"Correct Answer: {correct_answer_text}\n\n"
            "Instructions:\n"
            "1) Explain why the correct answer is right in simple language.\n"
            "2) Briefly mention why other options are not correct (single short line).\n"
            "3) Keep it exam-focused and practical.\n"
            "4) Keep response within 60-100 words.\n"
            "5) Output plain text only."
        )

        # 1) Primary: OpenAI
        openai_client = search_components.get('openai_client')
        if openai_client:
            try:
                response = openai_client.chat.completions.create(
                    model=search_components.get('openai_model', 'gpt-4o-mini'),
                    messages=[
                        {"role": "system", "content": "You are a precise educational assistant."},
                        {"role": "user", "content": prompt},
                    ],
                    max_tokens=140,
                    temperature=0.2,
                    top_p=0.9,
                    timeout=int(os.getenv('OPENAI_TIMEOUT_SECONDS', '20')),
                )
                content = (response.choices[0].message.content or '').strip()
                if content:
                    _set_cached_value(explanation_cache_key, content, ttl_seconds=86400)
                    return jsonify({
                        'status': 'success',
                        'provider': 'openai',
                        'explanation': content,
                        'request_id': request_id,
                        'elapsed_ms': int((time.time() - started_at) * 1000),
                    }), 200
            except Exception as e:
                app.logger.warning(f"OpenAI PYQ explanation failed, trying fallback: {e}")

        # 2) Fallback: Groq
        groq_client = search_components.get('client')
        if groq_client:
            primary_model = search_components.get('groq_model', os.getenv('GROQ_MODEL_NAME', 'llama-3.3-70b-versatile'))
            candidate_models = [primary_model] + [
                m for m in ['llama-3.3-70b-versatile', 'llama-3.1-8b-instant', 'mixtral-8x7b-32768']
                if m != primary_model
            ]
            for model_candidate in candidate_models:
                try:
                    response = groq_client.chat.completions.create(
                        messages=[
                            {"role": "system", "content": "You are a precise educational assistant."},
                            {"role": "user", "content": prompt},
                        ],
                        model=model_candidate,
                        max_tokens=140,
                        temperature=0.2,
                        top_p=0.9,
                    )
                    content = (response.choices[0].message.content or '').strip()
                    if content:
                        _set_cached_value(explanation_cache_key, content, ttl_seconds=86400)
                        return jsonify({
                            'status': 'success',
                            'provider': f'groq:{model_candidate}',
                            'explanation': content,
                            'request_id': request_id,
                            'elapsed_ms': int((time.time() - started_at) * 1000),
                        }), 200
                except Exception as e:
                    app.logger.warning(f"Groq PYQ explanation failed with {model_candidate}: {e}")
                    continue

        fallback_explanation = existing_explanation or (
            f"Correct answer: {correct_answer_text}. "
            "AI explanation is temporarily unavailable. Please try again shortly."
        )
        return jsonify({
            'status': 'fallback',
            'provider': 'none',
            'explanation': fallback_explanation,
            'request_id': request_id,
            'elapsed_ms': int((time.time() - started_at) * 1000),
        }), 200

    except Exception as e:
        app.logger.error(f"Error generating PYQ explanation: {str(e)}")
        return jsonify({'error': str(e)}), 500

if __name__ == "__main__":
    # Initialize the search system before starting the app
    initialize_search_system()
    
    is_production = os.getenv('FLASK_ENV') == 'production'
    port = int(os.getenv('PORT', 5000))
    
    if is_production:
        app.logger.info("🚀 Starting Flask API server in PRODUCTION mode...")
        app.logger.info(f"📡 CORS enabled for origins: {ALLOWED_ORIGINS}")
        app.logger.info(f"🔗 Server running on port {port}")
    else:
        print("🚀 Starting Flask API server in DEVELOPMENT mode...")
        print("📡 CORS enabled for React frontend")
        print("🔗 API endpoints:")
        print("   - POST /api/search - Search queries")
        print("   - GET /api/total-questions - Total questions count")
        print("   - GET /api/stats - System statistics")
        print("   - GET /api/health - Health check")
        print("   - GET /api/questions - Get questions with filtering")
        print("   - GET /api/filters - Get unique exam names and subjects for dropdowns")
        print("   - GET /api/books - Get inserted books")
        print("   - GET /api/inserted-pyqs - Get inserted PYQs")
        print("   - POST /api/pyq/search - Search PYQ questions with filters")
        print("   - GET /api/pyq/filters - Get available PYQ filter options")
        print("   - POST /api/pyq/random - Get random PYQ questions")
        print("   - GET /api/dashboard/stats - Dashboard statistics")
        print("   - GET /api/dashboard/subjects - Subject-wise stats")
        print("   - GET /api/dashboard/achievements - User achievements")
        print("   - GET /api/dashboard/goals - Learning goals")
        print("   - GET /api/dashboard/activity - Recent activity")
        print("   - POST /api/dashboard/track - Track user interaction")
        print("   - POST /api/dashboard/update-stats - Update user stats")
    
    # In production, Gunicorn will handle the server
    # This is only for local development
    if not is_production:
        app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)
    else:
        # For production, just initialize and let Gunicorn handle it
        app.logger.info("✅ Application ready for Gunicorn")

