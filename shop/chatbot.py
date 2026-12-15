"""TechMobi AI Assistant (RAG + LLM with smart local English NLP fallback).

- Builds live store & product context from Django models (Product, Category,
  ShopSettings, Page) so answers always reflect real prices, stock, and specs.
- If GEMINI_API_KEY, GROQ_API_KEY, or OPENAI_API_KEY is configured in the
  environment (or Django settings), uses that LLM via Python's built-in
  urllib (zero extra pip packages needed on cPanel) to answer any natural
  English question conversationally.
- Falls back cleanly to a natural-English local NLP engine when no API key
  is set or if the external API is unavailable.
"""
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from collections import Counter
from difflib import SequenceMatcher

from django.conf import settings
from django.urls import reverse

from .models import Category, Page, Product, ShopSettings

STOPWORDS = {
    'a', 'an', 'the', 'is', 'are', 'was', 'were', 'am', 'be', 'been', 'being',
    'do', 'does', 'did', 'have', 'has', 'had', 'can', 'could', 'will', 'would',
    'should', 'may', 'might', 'must', 'what', 'which', 'who', 'whom', 'whose',
    'where', 'when', 'why', 'how', 'this', 'that', 'these', 'those', 'it', 'its',
    'for', 'of', 'in', 'on', 'at', 'to', 'from', 'by', 'with', 'about', 'and',
    'or', 'but', 'if', 'me', 'my', 'your', 'you', 'we', 'our', 'they', 'their',
    'tell', 'give', 'show', 'need', 'want', 'please', 'plz', 'pls', 'any', 'some',
    'many', 'much', 'phone', 'phones', 'mobile', 'mobiles', 'product', 'products',
    'item', 'items', 'price', 'cost', 'tk', 'bdt', 'stock', 'available',
    'availability', 'spec', 'specs', 'specification', 'details', 'detail', 'info',
    'name', 'called',
}

SPEC_KEYWORDS = {
    'price': {'price', 'cost', 'rate', 'tk', 'bdt', 'discount', 'offer', 'expensive', 'cheap'},
    'stock': {'stock', 'available', 'availability', 'qty', 'quantity', 'left', 'buy'},
    'ram': {'ram', 'memory'},
    'storage': {'storage', 'rom', 'gb', 'tb', 'capacity'},
    'battery': {'battery', 'mah', 'backup'},
    'charging': {'charging', 'charger', 'watt', 'fast'},
    'camera': {'camera', 'mp', 'megapixel', 'selfie', 'photo', 'video'},
    'display': {'display', 'screen', 'amoled', 'oled', 'lcd', 'hz', 'refresh', 'inch'},
    'processor': {'processor', 'chipset', 'cpu', 'snapdragon', 'dimensity', 'exynos', 'bionic', 'helio', 'tensor', 'gaming'},
    'os': {'os', 'android', 'ios', 'version', 'operating', 'system'},
    'network': {'network', '5g', '4g', 'lte', 'wifi', 'bluetooth', 'nfc'},
    'sim': {'sim', 'esim', 'dual'},
    'color': {'color', 'colour', 'colors', 'colours'},
    'condition': {'condition', 'new', 'used', 'refurbished', 'original'},
    'warranty': {'warranty', 'guarantee'},
    'in_the_box': {'box', 'inside', 'included', 'accessories', 'cable', 'adapter'},
    'sku': {'sku', 'model', 'code'},
}


def _format_tk(amount):
    val = float(amount)
    if val.is_integer():
        return f"{int(val):,}"
    return f"{val:,.2f}"


def _tokenize(text):
    tokens = re.findall(r'[a-z0-9]+', (text or '').lower())
    return ' '.join(tokens), tokens


def _content_tokens(tokens):
    return [t for t in tokens if t not in STOPWORDS and len(t) > 1]


def _product_card(product):
    return {
        'id': product.pk,
        'name': product.name,
        'brand': product.brand,
        'price': _format_tk(product.discounted_price),
        'original_price': _format_tk(product.price),
        'discount_percent': product.discount_percent,
        'in_stock': product.in_stock,
        'url': reverse('shop:product_detail', args=[product.pk]),
        'image': product.image.url if product.image else '',
    }


_LAST_LLM_ERROR = ""
_LAST_LLM_OK = False


def _read_dotenv_keys():
    """Read key=value pairs from .env in project root or techmobi/ folder."""
    found = {}
    base = getattr(settings, 'BASE_DIR', None)
    if not base:
        return found, []
    checked = []
    for candidate in (base / '.env', base / 'techmobi' / '.env'):
        if candidate.is_file():
            checked.append(str(candidate))
            try:
                for raw in candidate.read_text(encoding='utf-8').splitlines():
                    line = raw.strip()
                    if line and not line.startswith('#') and '=' in line:
                        k, v = line.split('=', 1)
                        found.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            except OSError:
                pass
    return found, checked


def get_llm_status():
    cfg = _get_llm_config()
    _, env_files = _read_dotenv_keys()
    return {
        'configured': bool(cfg),
        'provider': cfg[0] if cfg else None,
        'model': cfg[2] if cfg else None,
        'key_prefix': (cfg[1][:6] + '...') if cfg and cfg[1] else None,
        'env_files_found': env_files,
        'last_ok': _LAST_LLM_OK,
        'last_error': _LAST_LLM_ERROR,
    }


def _score_products(query_norm, query_tokens, products):
    q_content = _content_tokens(query_tokens)
    if not q_content:
        return []

    docs = []
    df = Counter()
    for p in products:
        blob = ' '.join(filter(None, [
            p.name, p.brand, p.category.name if p.category else '',
            p.sku, p.short_description, p.description,
            p.highlights, p.processor, p.ram, p.storage, p.display,
            p.battery, p.camera, p.os, p.network, p.color, p.ai_notes, p.faq,
        ]))
        _, p_tokens = _tokenize(blob)
        tf = Counter(p_tokens)
        docs.append((p, tf, len(p_tokens) or 1))
        for term in tf:
            df[term] += 1

    n_docs = len(docs) or 1
    scored = []
    for p, tf, doc_len in docs:
        name_norm, name_tokens = _tokenize(f"{p.name} {p.brand}")
        score = 0.0

        if name_norm and name_norm in query_norm:
            score += 12.0
        elif query_norm in name_norm and len(query_norm) >= 4:
            score += 8.0

        if p.sku and p.sku.lower() in query_tokens:
            score += 10.0

        name_set = set(name_tokens)
        overlap = sum(1 for t in q_content if t in name_set)
        score += overlap * 3.5

        for qt in q_content:
            if len(qt) < 5:
                continue
            best_fuzzy = max((SequenceMatcher(None, qt, nt).ratio() for nt in name_set if len(nt) >= 5), default=0.0)
            if best_fuzzy >= 0.82:
                score += best_fuzzy * 2.5

        tfidf_score = 0.0
        for qt in q_content:
            if qt in tf:
                idf = math.log((n_docs + 1) / (df[qt] + 1)) + 1.0
                tfidf_score += (tf[qt] / doc_len) * idf * 10.0
        score += tfidf_score

        if score > 0.4:
            scored.append((score, p))

    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def _build_rag_context(all_products, settings_obj, context_product=None):
    """Build a concise, complete knowledge base of the store for the LLM."""
    categories = list(Category.objects.values_list('name', flat=True))
    brands = sorted({p.brand for p in all_products if p.brand})
    in_stock_count = sum(1 for p in all_products if p.in_stock)

    lines = [
        f"Store: TechMobi ({settings_obj.shop_address})",
        f"Phone: {settings_obj.shop_phone} | Email: {settings_obj.shop_email} | Hours: {settings_obj.opening_hours or 'Daily'}",
        f"Payment: Cash on Delivery (COD) across Bangladesh.",
        f"Delivery: Tk {_format_tk(settings_obj.delivery_charge_inside)} inside Dhaka, Tk {_format_tk(settings_obj.delivery_charge_outside)} outside Dhaka."
        + (f" Free delivery over Tk {_format_tk(settings_obj.free_delivery_threshold)}." if settings_obj.free_delivery_threshold else ""),
        f"Catalog Summary: {len(all_products)} total products ({in_stock_count} in stock). Categories: {', '.join(categories) or 'None'}. Brands: {', '.join(brands) or 'None'}.",
    ]
    if context_product:
        lines.append(f"User is currently viewing: {context_product.name} (ID {context_product.pk}).")

    lines.append("\nProducts:")
    for p in all_products[:60]:
        specs = ', '.join(f"{k}: {v}" for k, v in p.specs[:8])
        stock_str = f"In stock ({p.quantity})" if p.in_stock else "Out of stock"
        disc_str = f" ({p.discount_percent}% off, orig Tk {_format_tk(p.price)})" if p.discount_percent else ""
        notes = f" | Notes: {p.ai_notes.strip()[:160]}" if p.ai_notes.strip() else ""
        lines.append(
            f"- {p.name} | Brand: {p.brand or '-'} | Cat: {p.category.name if p.category else '-'} | "
            f"Price: Tk {_format_tk(p.discounted_price)}{disc_str} | {stock_str} | {specs}{notes}"
        )

    pages = Page.objects.filter(is_published=True)
    if pages:
        lines.append("\nStore Pages:")
        for pg in pages[:8]:
            snippet = ' '.join((pg.content or '').split())[:180]
            lines.append(f"- {pg.title}: {snippet}")

    return "\n".join(lines)


def _get_llm_config():
    """Return (provider, api_key, model) from env, .env, or Django settings, or None."""
    dotenv, _ = _read_dotenv_keys()

    def _get(name):
        return os.environ.get(name) or dotenv.get(name) or getattr(settings, name, '')

    gemini_key = _get('GEMINI_API_KEY')
    if gemini_key:
        return ('gemini', gemini_key, _get('GEMINI_MODEL') or 'gemini-2.5-flash')

    groq_key = _get('GROQ_API_KEY')
    if groq_key:
        return ('openai_compat', groq_key, _get('GROQ_MODEL') or 'llama-3.3-70b-versatile',
                'https://api.groq.com/openai/v1/chat/completions')

    openai_key = _get('OPENAI_API_KEY')
    if openai_key:
        return ('openai_compat', openai_key, _get('OPENAI_MODEL') or 'gpt-4o-mini',
                'https://api.openai.com/v1/chat/completions')

    return None


def _call_llm(message, history, system_prompt):
    """Call configured LLM using stdlib urllib. Returns reply string or None on failure."""
    global _LAST_LLM_ERROR, _LAST_LLM_OK
    cfg = _get_llm_config()
    if not cfg:
        _LAST_LLM_ERROR = "No GEMINI_API_KEY / GROQ_API_KEY / OPENAI_API_KEY found in environment."
        _LAST_LLM_OK = False
        return None

    try:
        if cfg[0] == 'gemini':
            _, api_key, model = cfg
            contents = []
            for turn in (history or [])[-6:]:
                role = 'user' if turn.get('role') == 'user' else 'model'
                text = str(turn.get('text', '')).strip()
                if text:
                    contents.append({'role': role, 'parts': [{'text': text}]})
            contents.append({'role': 'user', 'parts': [{'text': message}]})

            body = json.dumps({
                'system_instruction': {'parts': [{'text': system_prompt}]},
                'contents': contents,
                'generationConfig': {'temperature': 0.4, 'maxOutputTokens': 350},
            }).encode('utf-8')

            models_to_try = [model] + [m for m in ('gemini-2.5-flash', 'gemini-2.0-flash') if m != model]
            is_vertex_key = api_key.startswith('AQ.')
            for m_name in models_to_try:
                if is_vertex_key:
                    url = f"https://aiplatform.googleapis.com/v1/publishers/google/models/{m_name}:generateContent?key={api_key}"
                else:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{m_name}:generateContent?key={api_key}"
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={
                        'Content-Type': 'application/json',
                        'Accept': 'application/json',
                        'User-Agent': 'TechMobi-Piku/1.0',
                    },
                    method='POST',
                )
                try:
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        data = json.loads(resp.read().decode('utf-8'))
                    candidates = data.get('candidates') or []
                    if candidates:
                        parts = candidates[0].get('content', {}).get('parts', [])
                        if parts:
                            _LAST_LLM_OK = True
                            _LAST_LLM_ERROR = ""
                            return parts[0].get('text', '').strip()
                except urllib.error.HTTPError as e:
                    err_body = ''
                    try:
                        err_body = e.read().decode('utf-8', errors='replace')[:300]
                    except Exception:
                        pass
                    _LAST_LLM_OK = False
                    _LAST_LLM_ERROR = f"Gemini HTTP {e.code} ({m_name}): {err_body}"
                    print(f"[TechMobi AI] {_LAST_LLM_ERROR}", file=sys.stderr)
                    continue

        elif cfg[0] == 'openai_compat':
            _, api_key, model, endpoint = cfg
            messages = [{'role': 'system', 'content': system_prompt}]
            for turn in (history or [])[-6:]:
                role = 'user' if turn.get('role') == 'user' else 'assistant'
                text = str(turn.get('text', '')).strip()
                if text:
                    messages.append({'role': role, 'content': text})
            messages.append({'role': 'user', 'content': message})

            headers = {
                'Content-Type': 'application/json',
                'Accept': 'application/json',
                'Authorization': f'Bearer {api_key}',
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            }

            models_to_try = [model]
            if 'api.groq.com' in endpoint:
                for fallback_m in ('llama-3.3-70b-versatile', 'openai/gpt-oss-20b', 'llama-3.1-8b-instant', 'gemma2-9b-it'):
                    if fallback_m not in models_to_try:
                        models_to_try.append(fallback_m)
                # Also dynamically discover available models from Groq /models if needed
                try:
                    m_req = urllib.request.Request('https://api.groq.com/openai/v1/models', headers=headers, method='GET')
                    with urllib.request.urlopen(m_req, timeout=6) as m_resp:
                        m_data = json.loads(m_resp.read().decode('utf-8'))
                    for m_obj in m_data.get('data') or []:
                        mid = m_obj.get('id', '')
                        if mid and 'whisper' not in mid and 'guard' not in mid and 'tts' not in mid and mid not in models_to_try:
                            models_to_try.append(mid)
                except Exception:
                    pass

            for m_name in models_to_try[:6]:
                body = json.dumps({
                    'model': m_name,
                    'messages': messages,
                    'temperature': 0.4,
                    'max_tokens': 350,
                }).encode('utf-8')
                req = urllib.request.Request(endpoint, data=body, headers=headers, method='POST')
                try:
                    with urllib.request.urlopen(req, timeout=12) as resp:
                        data = json.loads(resp.read().decode('utf-8'))
                    choices = data.get('choices') or []
                    if choices:
                        _LAST_LLM_OK = True
                        _LAST_LLM_ERROR = ""
                        return choices[0].get('message', {}).get('content', '').strip()
                except urllib.error.HTTPError as e:
                    err_body = ''
                    try:
                        err_body = e.read().decode('utf-8', errors='replace')[:300]
                    except Exception:
                        pass
                    _LAST_LLM_OK = False
                    _LAST_LLM_ERROR = f"LLM HTTP {e.code} ({m_name}): {err_body}"
                    print(f"[TechMobi AI] {_LAST_LLM_ERROR}", file=sys.stderr)
                    if e.code == 404 or 'model_not_found' in err_body:
                        continue
                    return None
            return None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, KeyError) as e:
        _LAST_LLM_OK = False
        _LAST_LLM_ERROR = str(e)
        print(f"[TechMobi AI] LLM error: {e}", file=sys.stderr)
        return None
    return None


def _extract_budget(norm_text):
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*k\b', norm_text)
    if m:
        return int(float(m.group(1).replace(',', '')) * 1000)
    matches = re.findall(r'\b(\d{4,7})\b', norm_text)
    if matches:
        return int(matches[0])
    return None


def _detect_spec_intents(tokens):
    token_set = set(tokens)
    return [key for key, kws in SPEC_KEYWORDS.items() if token_set & kws]


def _answer_product_spec(product, spec_intents, query_norm):
    for q, a in product.faq_pairs:
        _, q_toks = _tokenize(q)
        q_content = set(_content_tokens(q_toks))
        user_content = set(_content_tokens(query_norm.split()))
        if q_content and len(q_content & user_content) >= max(2, len(q_content) // 2):
            return a

    parts = []
    for intent in spec_intents:
        if intent == 'price':
            if product.discount_percent:
                parts.append(
                    f"{product.name} is priced at Tk {_format_tk(product.discounted_price)} "
                    f"({product.discount_percent}% off from Tk {_format_tk(product.price)})."
                )
            else:
                parts.append(f"{product.name} is priced at Tk {_format_tk(product.price)}.")
        elif intent == 'stock':
            if product.in_stock:
                parts.append(f"Yes, {product.name} is currently in stock ({product.quantity} units available).")
            else:
                parts.append(f"Sorry, {product.name} is currently out of stock.")
        elif intent == 'ram' and product.ram:
            parts.append(f"{product.name} comes with {product.ram} of RAM.")
        elif intent == 'storage' and product.storage:
            parts.append(f"{product.name} has {product.storage} of internal storage.")
        elif intent == 'battery' and product.battery:
            extra = f" with {product.charging}" if product.charging else ""
            parts.append(f"{product.name} packs a {product.battery} battery{extra}.")
        elif intent == 'charging' and product.charging:
            parts.append(f"{product.name} supports {product.charging}.")
        elif intent == 'camera' and product.camera:
            parts.append(f"{product.name} features a {product.camera} camera setup.")
        elif intent == 'display' and product.display:
            parts.append(f"{product.name} has a {product.display} display.")
        elif intent == 'processor' and product.processor:
            parts.append(f"{product.name} is powered by {product.processor}.")
        elif intent == 'os' and product.os:
            parts.append(f"{product.name} runs on {product.os}.")
        elif intent == 'network' and product.network:
            parts.append(f"{product.name} supports {product.network}.")
        elif intent == 'sim' and product.sim:
            parts.append(f"{product.name} supports {product.sim}.")
        elif intent == 'color' and product.color:
            parts.append(f"{product.name} is available in {product.color}.")
        elif intent == 'condition':
            parts.append(f"{product.name} is in {product.get_condition_display()} condition.")
        elif intent == 'warranty':
            w = product.warranty_label or "no warranty"
            parts.append(f"{product.name} includes a {w} warranty." if product.warranty_months else f"{product.name} does not include a warranty.")
        elif intent == 'in_the_box' and product.box_list:
            parts.append(f"Inside the {product.name} box, you get: {', '.join(product.box_list)}.")
        elif intent == 'sku' and product.sku:
            parts.append(f"The model/SKU code for {product.name} is {product.sku}.")

    if parts:
        seen = []
        for p in parts:
            if p not in seen:
                seen.append(p)
        return ' '.join(seen[:2])

    stock_txt = "in stock" if product.in_stock else "currently out of stock"
    key_specs = [v for v in [product.ram, product.storage, product.camera, product.battery] if v]
    spec_str = f" with {', '.join(key_specs[:3])}" if key_specs else ""
    return f"{product.name} is Tk {_format_tk(product.discounted_price)} ({stock_txt}){spec_str}."


def _local_nlp_answer(raw, norm_text, tokens, all_products, settings_obj, context_product):
    """Natural-English local NLP fallback when no external LLM key is configured."""
    token_set = set(tokens)
    brands = sorted({p.brand for p in all_products if p.brand})
    categories = list(Category.objects.values_list('name', flat=True))
    in_stock_products = [p for p in all_products if p.in_stock]

    # 1. Greetings, acknowledgments & identity
    greetings = {'hi', 'hello', 'hey', 'hlw', 'greetings', 'good', 'morning', 'afternoon', 'evening'}
    if token_set <= greetings or (len(tokens) <= 3 and token_set & {'hi', 'hello', 'hey', 'hlw'}):
        return {
            'reply': "Hi, I'm Piku, TechMobi's AI shopping assistant! Ask me anything about our phones, accessories, prices, specs, or delivery.",
            'products': [],
            'suggestions': ['How many products do you have?', 'Phones under Tk 25,000', 'Delivery charge?'],
            'intent': 'greeting',
        }

    if ('name' in token_set and token_set & {'your', 'you', 'bot', 'ai'}) or (
        'who' in token_set and 'you' in token_set
    ) or ('what' in token_set and 'you' in token_set and 'do' in token_set):
        return {
            'reply': "Hi, I'm Piku! I'm TechMobi's AI assistant—I can help you explore products, check prices and specs, compare models, or answer delivery questions.",
            'products': [],
            'suggestions': ['How many products do you have?', 'Featured phones', 'What brands do you sell?'],
            'intent': 'identity',
        }

    acks = {'great', 'ok', 'okay', 'cool', 'nice', 'awesome', 'perfect', 'thanks', 'thank', 'ty', 'thx', 'alright', 'sure', 'got', 'understood', 'fine', 'wow'}
    if token_set <= acks or (len(tokens) <= 3 and token_set & {'thanks', 'thank', 'great', 'awesome', 'okay', 'ok'}):
        return {
            'reply': "Glad to help! Let me know if you'd like to check any product, compare models, or ask about delivery.",
            'products': [],
            'suggestions': ['Featured phones', 'What brands do you sell?', 'Phones under Tk 25,000'],
            'intent': 'acknowledgment',
        }

    if token_set & {'bye', 'goodbye', 'cya', 'later'}:
        return {
            'reply': "Goodbye! Feel free to come back anytime if you have more questions.",
            'products': [],
            'suggestions': ['Featured phones', 'Delivery charge?'],
            'intent': 'goodbye',
        }

    if token_set & {'developer', 'creator', 'maker', 'author', 'built', 'created', 'made'} and token_set & {
        'who', 'you', 'your', 'this', 'site', 'website', 'bot', 'ai', 'piku', 'techmobi', 'app'
    }:
        return {
            'reply': "TechMobi and I (Piku) were developed by MD Sobuj.",
            'products': [],
            'suggestions': ['How many products do you have?', 'Featured phones', 'Delivery charge?'],
            'intent': 'developer',
        }

    # 2. Catalog count / inventory overview ("how many products do you have?", "what do you sell?")
    if (('how' in token_set and 'many' in token_set) or 'total' in token_set or 'count' in token_set) and (
        token_set & {'product', 'products', 'phone', 'phones', 'item', 'items', 'stock', 'have', 'sell', 'store'}
    ):
        cat_txt = f" across {', '.join(categories)}" if categories else ""
        return {
            'reply': f"We currently have {len(all_products)} products in our store ({len(in_stock_products)} in stock right now){cat_txt}.",
            'products': [_product_card(p) for p in in_stock_products[:3]],
            'suggestions': ['What brands do you sell?', 'Featured phones', 'Cheapest phone'],
            'intent': 'catalog_count',
        }

    if ('what' in token_set and ('sell' in token_set or 'have' in token_set or 'offer' in token_set)) and not _content_tokens(tokens):
        return {
            'reply': f"We carry {len(all_products)} products across {', '.join(categories) or 'multiple categories'}, featuring brands like {', '.join(brands[:5]) or 'top mobile brands'}.",
            'products': [_product_card(p) for p in in_stock_products[:3]],
            'suggestions': ['Featured phones', 'Phones under Tk 30,000', 'Delivery charge?'],
            'intent': 'catalog_overview',
        }

    # 3. Store & policy questions
    if token_set & {'delivery', 'shipping', 'courier', 'dhaka'}:
        inside = _format_tk(settings_obj.delivery_charge_inside)
        outside = _format_tk(settings_obj.delivery_charge_outside)
        free_over = settings_obj.free_delivery_threshold
        free_txt = f" Orders over Tk {_format_tk(free_over)} qualify for free delivery." if free_over else ""
        return {
            'reply': f"Delivery is Tk {inside} inside Dhaka and Tk {outside} outside Dhaka.{free_txt}",
            'products': [],
            'suggestions': ['How can I pay?', 'How do I track my order?', 'Featured phones'],
            'intent': 'delivery',
        }

    if token_set & {'payment', 'pay', 'cod', 'bkash', 'nagad', 'card', 'cash'}:
        return {
            'reply': "We support Cash on Delivery (COD) nationwide across Bangladesh, so you pay when your order arrives.",
            'products': [],
            'suggestions': ['Delivery charge?', 'How do I track my order?'],
            'intent': 'payment',
        }

    if token_set & {'track', 'tracking'} or ('order' in token_set and token_set & {'status', 'where', 'check', 'my'}):
        return {
            'reply': f"You can track your order anytime using your order number at {reverse('shop:track_order')}.",
            'products': [],
            'suggestions': ['Delivery charge?', 'Contact support'],
            'intent': 'track_order',
        }

    if token_set & {'order', 'buy', 'purchase', 'checkout'} and token_set & {'how', 'can', 'place', 'want'}:
        return {
            'reply': "To order, open any product page, click 'Add to Cart', and proceed to checkout—we deliver nationwide with Cash on Delivery!",
            'products': [],
            'suggestions': ['Delivery charge?', 'Featured phones', 'How do I track my order?'],
            'intent': 'how_to_order',
        }

    if token_set & {'address', 'location', 'contact', 'call', 'email', 'whatsapp', 'hours', 'open'} and not context_product:
        if not any(_tokenize(p.name)[0] in norm_text for p in all_products):
            hours = f" ({settings_obj.opening_hours})" if settings_obj.opening_hours else ""
            return {
                'reply': f"TechMobi is located at {settings_obj.shop_address}. You can reach us at {settings_obj.shop_phone} or {settings_obj.shop_email}{hours}.",
                'products': [],
                'suggestions': ['Delivery charge?', 'Payment method?'],
                'intent': 'contact',
            }

    # 4. Budget / rankings / categories / brands
    budget = _extract_budget(norm_text)
    if budget and (token_set & {'under', 'below', 'within', 'budget', 'max', 'less', 'cheaper', 'tk', 'phone', 'phones', 'mobile'}):
        matches = [p for p in in_stock_products if p.discounted_price <= budget]
        matches.sort(key=lambda x: (not x.is_featured, -float(x.discounted_price)))
        if matches:
            names = ', '.join(f"{p.name} (Tk {_format_tk(p.discounted_price)})" for p in matches[:3])
            return {
                'reply': f"Here are our top in-stock options under Tk {_format_tk(budget)}: {names}.",
                'products': [_product_card(p) for p in matches[:4]],
                'suggestions': ['Cheapest phone', 'Featured phones'],
                'intent': 'budget_filter',
            }
        return {
            'reply': f"We don't have any in-stock products under Tk {_format_tk(budget)} right now, though our most affordable item starts at Tk {_format_tk(min((p.discounted_price for p in in_stock_products), default=0))}.",
            'products': [],
            'suggestions': ['Cheapest phone', 'What brands do you sell?'],
            'intent': 'budget_filter',
        }

    if token_set & {'cheapest', 'cheap', 'lowest', 'affordable'}:
        if in_stock_products:
            cheapest = min(in_stock_products, key=lambda p: p.discounted_price)
            return {
                'reply': f"Our most affordable in-stock product is {cheapest.name} at Tk {_format_tk(cheapest.discounted_price)}.",
                'products': [_product_card(cheapest)],
                'suggestions': [f"Tell me about {cheapest.name}", 'Featured phones'],
                'intent': 'cheapest',
            }

    if token_set & {'expensive', 'costliest', 'highest', 'flagship', 'premium'}:
        if in_stock_products:
            top = max(in_stock_products, key=lambda p: p.discounted_price)
            return {
                'reply': f"Our top flagship in stock is {top.name} at Tk {_format_tk(top.discounted_price)}.",
                'products': [_product_card(top)],
                'suggestions': [f"Tell me about {top.name}", 'Cheapest phone'],
                'intent': 'expensive',
            }

    if token_set & {'discount', 'offer', 'sale', 'deals'} and not context_product:
        discounted = sorted([p for p in in_stock_products if p.discount_percent > 0], key=lambda p: -p.discount_percent)
        if discounted:
            summary = ', '.join(f"{p.name} ({p.discount_percent}% off)" for p in discounted[:3])
            return {
                'reply': f"We currently have discounts on: {summary}.",
                'products': [_product_card(p) for p in discounted[:4]],
                'suggestions': ['Featured phones', 'Delivery charge?'],
                'intent': 'discount_list',
            }

    if token_set & {'category', 'categories'}:
        return {
            'reply': f"We have {len(categories)} categories: {', '.join(categories)}." if categories else "We carry smartphones and tech accessories.",
            'products': [],
            'suggestions': ['What brands do you sell?', 'Featured phones'],
            'intent': 'categories',
        }

    if token_set & {'brand', 'brands'}:
        return {
            'reply': f"We currently carry products from {', '.join(brands)}." if brands else "We carry multiple popular smartphone brands.",
            'products': [],
            'suggestions': ['Featured phones', 'How many products do you have?'],
            'intent': 'brands',
        }

    if token_set & {'featured', 'recommend', 'best', 'popular'} and len(_content_tokens(tokens)) <= 2:
        featured = [p for p in in_stock_products if p.is_featured][:4] or in_stock_products[:4]
        if featured:
            names = ', '.join(f"{p.name} (Tk {_format_tk(p.discounted_price)})" for p in featured[:3])
            return {
                'reply': f"Our top recommended picks in stock are {names}.",
                'products': [_product_card(p) for p in featured],
                'suggestions': ['Phones under Tk 30,000', 'Delivery charge?'],
                'intent': 'featured',
            }

    # 5. Product search & spec Q&A
    scored = _score_products(norm_text, tokens, all_products)
    spec_intents = _detect_spec_intents(tokens)

    if scored and scored[0][0] >= 1.8:
        best_product = scored[0][1]
        if len(_content_tokens(tokens)) <= 2 and not spec_intents and len(scored) > 1 and scored[1][0] >= scored[0][0] * 0.7:
            top_group = [p for s, p in scored[:4] if s >= scored[0][0] * 0.65]
            summary = ', '.join(f"{p.name} (Tk {_format_tk(p.discounted_price)})" for p in top_group[:3])
            return {
                'reply': f"Here's what we have matching that: {summary}.",
                'products': [_product_card(p) for p in top_group],
                'suggestions': [f"What are {top_group[0].name} specs?", f"Is {top_group[0].name} in stock?"],
                'intent': 'product_list',
            }
        return {
            'reply': _answer_product_spec(best_product, spec_intents, norm_text),
            'products': [_product_card(best_product)],
            'suggestions': [
                f"What is {best_product.name}'s price?",
                f"Does {best_product.name} have a warranty?",
            ],
            'intent': 'product_qa',
        }

    if context_product is not None and spec_intents:
        return {
            'reply': _answer_product_spec(context_product, spec_intents, norm_text),
            'products': [_product_card(context_product)],
            'suggestions': [
                f"What is {context_product.name}'s price?",
                f"Is {context_product.name} in stock?",
            ],
            'intent': 'product_qa',
        }

    # 6. CMS pages
    for page in Page.objects.filter(is_published=True):
        _, p_toks = _tokenize(f"{page.title} {page.slug}")
        if set(_content_tokens(p_toks)) & set(_content_tokens(tokens)):
            snippet = ' '.join((page.content or '').split())[:150]
            if len(page.content or '') > 150:
                snippet = snippet.rstrip() + '...'
            return {
                'reply': f"{page.title}: {snippet}",
                'products': [],
                'suggestions': ['Delivery charge?', 'Payment method?'],
                'intent': 'page',
            }

    # 7. Natural general fallback
    return {
        'reply': "I'm Piku, TechMobi's AI assistant! You can ask me how many products we have, which brands we carry, specific phone specs or prices, or how to order.",
        'products': [],
        'suggestions': ['How many products do you have?', 'What brands do you sell?', 'Delivery charge?'],
        'intent': 'fallback',
    }


def answer_question(message, product_id=None, history=None):
    """Answer any natural English question about TechMobi products and store."""
    raw = (message or '').strip()
    if not raw:
        return {
            'reply': "Ask me anything in English about our products, prices, specs, stock, or delivery!",
            'products': [],
            'suggestions': ['How many products do you have?', 'Phones under Tk 25,000', 'Delivery charge?'],
            'intent': 'empty',
        }

    norm_text, tokens = _tokenize(raw)
    all_products = list(Product.objects.select_related('category').all())
    settings_obj = ShopSettings.load()
    context_product = None
    if product_id:
        context_product = next((p for p in all_products if p.pk == int(product_id)), None)

    # Try real LLM (RAG) first if API key is configured
    rag_context = _build_rag_context(all_products, settings_obj, context_product)
    system_prompt = (
        "Your name is Piku, and you are TechMobi's friendly, intelligent AI shopping assistant. "
        "Your developer / creator is MD Sobuj (if anyone asks who built, created, or developed you or TechMobi, answer clearly that MD Sobuj developed it). "
        "When greeting users or asked your name, introduce yourself as Piku from TechMobi. "
        "Language rule: Detect the user's language—if the user writes in Bengali or Banglish (Romanized Bengali like 'tor nam ki', 'dam koto', 'kemon acho', 'ki ki ache'), reply in natural, polite Bengali (বাংলা স্ক্রিপ্টে). "
        "If the user writes in English, reply in natural, clear, concise English. "
        "Keep answers concise (1 to 3 sentences). "
        "You can answer any natural question—including greetings, general tech advice, product counts, brands, "
        "comparisons, recommendations, specific specs, prices, stock, or store policies. "
        "For TechMobi store facts, prices, and stock, rely strictly on the live store data below. "
        "If a requested brand or product is not in the store data, say so politely and mention what IS available.\n\n"
        + rag_context
    )
    llm_reply = _call_llm(raw, history, system_prompt)
    if llm_reply:
        scored = _score_products(norm_text, tokens, all_products)
        matched_cards = [_product_card(p) for s, p in scored[:3] if s >= 2.2]
        if not matched_cards:
            # Also check if the LLM mentioned specific products by name in its reply
            reply_low = llm_reply.lower()
            matched_cards = [_product_card(p) for p in all_products if p.name.lower() in reply_low][:3]
        return {
            'reply': llm_reply,
            'products': matched_cards,
            'suggestions': ['Compare top phones', 'Phones under Tk 30,000', 'Delivery charge?'],
            'intent': 'llm_rag',
        }

    # Otherwise use natural-English local NLP engine
    return _local_nlp_answer(raw, norm_text, tokens, all_products, settings_obj, context_product)
