"""Built-in TechMobi AI / NLP Product & Store Assistant.

Pure Python + Django ORM (no external paid API or heavy ML dependencies required),
so it runs reliably on shared cPanel hosting and answers product, spec, stock,
budget, and store-policy questions in concise one-line responses.
"""
import math
import re
from collections import Counter
from difflib import SequenceMatcher

from django.urls import reverse

from .models import Category, Page, Product, ShopSettings

# Stopwords ignored during product matching so common question words don't skew scores.
STOPWORDS = {
    'a', 'an', 'the', 'is', 'are', 'was', 'were', 'am', 'be', 'been', 'being',
    'do', 'does', 'did', 'have', 'has', 'had', 'can', 'could', 'will', 'would',
    'what', 'which', 'who', 'whom', 'whose', 'where', 'when', 'why', 'how',
    'this', 'that', 'these', 'those', 'it', 'its', 'for', 'of', 'in', 'on',
    'at', 'to', 'from', 'by', 'with', 'about', 'and', 'or', 'but', 'if', 'me',
    'my', 'your', 'you', 'we', 'our', 'tell', 'give', 'show', 'need', 'want',
    'please', 'plz', 'pls', 'bro', 'vai', 'bhai', 'er', 'ta', 'ti', 'te', 'ke',
    'ki', 'koto', 'ache', 'ase', 'nai', 'nei', 'kemon', 'kobe', 'koi', 'kothay',
    'moddhe', 'under', 'below', 'within', 'price', 'cost', 'dam', 'taka', 'tk',
    'bdt', 'stock', 'available', 'availability', 'spec', 'specs', 'specification',
    'details', 'detail', 'info', 'phone', 'mobile', 'product', 'item',
}

# Bengali & Banglish -> normalized English keywords
SYNONYM_MAP = {
    'দাম': 'price',
    'কত': 'koto',
    'টাকা': 'tk',
    'স্টক': 'stock',
    'আছে': 'available',
    'নাই': 'out',
    'ব্যাটারি': 'battery',
    'ক্যামেরা': 'camera',
    'র‍্যাম': 'ram',
    'র্যাম': 'ram',
    'স্টোরেজ': 'storage',
    'মেমোরি': 'storage',
    'ডিসপ্লে': 'display',
    'স্ক্রিন': 'display',
    'প্রসেসর': 'processor',
    'চিপসেট': 'processor',
    'চার্জিং': 'charging',
    'চার্জার': 'charging',
    'ওয়ারেন্টি': 'warranty',
    'ওয়ারেন্টি': 'warranty',
    'গ্যারান্টি': 'warranty',
    'ডেলিভারি': 'delivery',
    'চার্জ': 'charge',
    'ঠিকানা': 'address',
    'লোকেশন': 'address',
    'কোথায়': 'address',
    'কোথায়': 'address',
    'অর্ডার': 'order',
    'ট্র্যাক': 'track',
    'ডিসকাউন্ট': 'discount',
    'অফার': 'discount',
    'ছাড়': 'discount',
    'ছাড়': 'discount',
    'সস্তা': 'cheapest',
    'বাজেট': 'budget',
    'ফোন': 'phone',
    'মোবাইল': 'phone',
    'কালার': 'color',
    'রং': 'color',
    'সিম': 'sim',
    'নেটওয়ার্ক': 'network',
    'নেটওয়ার্ক': 'network',
    'বক্স': 'box',
}

SPEC_KEYWORDS = {
    'price': {'price', 'cost', 'dam', 'koto', 'rate', 'tk', 'taka', 'bdt', 'discount', 'offer'},
    'stock': {'stock', 'available', 'availability', 'ache', 'ase', 'nai', 'nei', 'qty', 'quantity', 'left'},
    'ram': {'ram', 'memory'},
    'storage': {'storage', 'rom', 'gb', 'tb', 'capacity'},
    'battery': {'battery', 'mah', 'backup'},
    'charging': {'charging', 'charger', 'watt', 'fast'},
    'camera': {'camera', 'mp', 'megapixel', 'selfie', 'photo', 'video'},
    'display': {'display', 'screen', 'amoled', 'oled', 'lcd', 'hz', 'refresh', 'inch'},
    'processor': {'processor', 'chipset', 'cpu', 'snapdragon', 'dimensity', 'exynos', 'bionic', 'helio', 'tensor'},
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
    """Format Decimal/number like 24990.00 -> '24,990'."""
    val = float(amount)
    if val.is_integer():
        return f"{int(val):,}"
    return f"{val:,.2f}"


def _normalize(text):
    text = (text or '').strip().lower()
    for src, dst in SYNONYM_MAP.items():
        text = text.replace(src, f' {dst} ')
    tokens = re.findall(r'[a-z0-9]+', text)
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


def _extract_budget(norm_text):
    """Extract numeric budget like 'under 25000', '20k', '30,000 tk'."""
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*k\b', norm_text)
    if m:
        return int(float(m.group(1).replace(',', '')) * 1000)
    matches = re.findall(r'\b(\d{4,7})\b', norm_text)
    if matches:
        return int(matches[0])
    return None


def _detect_spec_intents(tokens):
    token_set = set(tokens)
    matched = []
    for key, kws in SPEC_KEYWORDS.items():
        if token_set & kws:
            matched.append(key)
    return matched


def _score_products(query_norm, query_tokens, products):
    """Score products using exact name match + fuzzy similarity + TF-IDF overlap."""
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
        _, p_tokens = _normalize(blob)
        tf = Counter(p_tokens)
        docs.append((p, tf, len(p_tokens) or 1))
        for term in tf:
            df[term] += 1

    n_docs = len(docs) or 1
    scored = []
    for p, tf, doc_len in docs:
        name_norm, name_tokens = _normalize(f"{p.name} {p.brand}")
        score = 0.0

        # 1. Exact/substring name match
        if name_norm and name_norm in query_norm:
            score += 12.0
        elif query_norm in name_norm and len(query_norm) >= 4:
            score += 8.0

        # 2. SKU match
        if p.sku and p.sku.lower() in query_tokens:
            score += 10.0

        # 3. Direct token overlap on product name + brand
        name_set = set(name_tokens)
        overlap = sum(1 for t in q_content if t in name_set)
        score += overlap * 3.5

        # 4. Fuzzy match for typos against product name tokens
        for qt in q_content:
            best_fuzzy = max((SequenceMatcher(None, qt, nt).ratio() for nt in name_set), default=0.0)
            if best_fuzzy >= 0.82:
                score += best_fuzzy * 2.5

        # 5. TF-IDF weighted match across all product text
        tfidf_score = 0.0
        for qt in q_content:
            if qt in tf:
                idf = math.log((n_docs + 1) / (df[qt] + 1)) + 1.0
                tfidf_score += (tf[qt] / doc_len) * idf * 10.0
        score += tfidf_score

        if score > 0.5:
            scored.append((score, p))

    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def _answer_product_spec(product, spec_intents, query_norm):
    """Return a concise one-line answer for the matched product and requested spec."""
    # Check product-specific FAQ first if question resembles one
    for q, a in product.faq_pairs:
        q_norm, q_toks = _normalize(q)
        q_content = set(_content_tokens(q_toks))
        user_content = set(_content_tokens(query_norm.split()))
        if q_content and len(q_content & user_content) >= max(2, len(q_content) // 2):
            return a

    parts = []
    for intent in spec_intents:
        if intent == 'price':
            if product.discount_percent:
                parts.append(
                    f"{product.name} costs Tk {_format_tk(product.discounted_price)} "
                    f"({product.discount_percent}% off from Tk {_format_tk(product.price)})."
                )
            else:
                parts.append(f"{product.name} costs Tk {_format_tk(product.price)}.")
        elif intent == 'stock':
            if product.in_stock:
                parts.append(f"Yes, {product.name} is in stock ({product.quantity} available).")
            else:
                parts.append(f"Sorry, {product.name} is currently out of stock.")
        elif intent == 'ram' and product.ram:
            parts.append(f"{product.name} has {product.ram} RAM.")
        elif intent == 'storage' and product.storage:
            parts.append(f"{product.name} has {product.storage} storage.")
        elif intent == 'battery' and product.battery:
            extra = f" with {product.charging}" if product.charging else ""
            parts.append(f"{product.name} has a {product.battery} battery{extra}.")
        elif intent == 'charging' and product.charging:
            parts.append(f"{product.name} supports {product.charging}.")
        elif intent == 'camera' and product.camera:
            parts.append(f"{product.name} features a {product.camera} camera.")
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
            parts.append(f"{product.name} is {product.get_condition_display()}.")
        elif intent == 'warranty':
            w = product.warranty_label or "No warranty"
            parts.append(f"{product.name} comes with {w} warranty." if product.warranty_months else f"{product.name} has no warranty.")
        elif intent == 'in_the_box' and product.box_list:
            parts.append(f"In the box for {product.name}: {', '.join(product.box_list)}.")
        elif intent == 'sku' and product.sku:
            parts.append(f"SKU for {product.name} is {product.sku}.")

    if parts:
        # Deduplicate while preserving order, keep it concise
        seen = []
        for p in parts:
            if p not in seen:
                seen.append(p)
        return ' '.join(seen[:2])

    # General one-line summary of the product
    stock_txt = "In stock" if product.in_stock else "Out of stock"
    key_specs = [v for v in [product.ram, product.storage, product.camera, product.battery] if v]
    spec_str = f" ({', '.join(key_specs[:3])})" if key_specs else ""
    return f"{product.name} is Tk {_format_tk(product.discounted_price)} — {stock_txt}{spec_str}."


def answer_question(message, product_id=None):
    """Process a user question and return a structured one-line response dict."""
    raw = (message or '').strip()
    if not raw:
        return {
            'reply': "Ask me anything about our products, prices, specs, stock, or delivery!",
            'products': [],
            'suggestions': ['In-stock phones', 'Phones under Tk 25,000', 'Delivery charge?'],
            'intent': 'empty',
        }

    norm_text, tokens = _normalize(raw)
    token_set = set(tokens)
    settings_obj = ShopSettings.load()

    # 1. Greetings
    greetings = {'hi', 'hello', 'hey', 'hlw', 'salam', 'assalamu', 'alaikum', 'good', 'morning', 'evening'}
    if token_set <= greetings or (len(tokens) <= 3 and token_set & {'hi', 'hello', 'hey', 'hlw', 'salam'}):
        return {
            'reply': "Hello! I'm TechMobi AI — ask me any product price, spec, stock, or delivery question.",
            'products': [],
            'suggestions': ['Featured phones', 'Phones under Tk 30,000', 'Delivery charge?'],
            'intent': 'greeting',
        }

    # 2. Store / Policy Intents (check before product matching if no product is named)
    if token_set & {'delivery', 'shipping', 'courier', 'dhaka'}:
        inside = _format_tk(settings_obj.delivery_charge_inside)
        outside = _format_tk(settings_obj.delivery_charge_outside)
        free_over = settings_obj.free_delivery_threshold
        free_txt = f" Free delivery on orders over Tk {_format_tk(free_over)}." if free_over else ""
        return {
            'reply': f"Delivery is Tk {inside} inside Dhaka and Tk {outside} outside Dhaka.{free_txt}",
            'products': [],
            'suggestions': ['Payment method?', 'Track my order', 'Show featured phones'],
            'intent': 'delivery',
        }

    if token_set & {'payment', 'pay', 'cod', 'bkash', 'nagad', 'card', 'cash'}:
        return {
            'reply': "We accept Cash on Delivery (COD) nationwide across Bangladesh — pay when you receive your order.",
            'products': [],
            'suggestions': ['Delivery charge?', 'Warranty policy', 'In-stock phones'],
            'intent': 'payment',
        }

    if token_set & {'track', 'tracking'} or ('order' in token_set and token_set & {'status', 'where', 'check', 'my'}):
        return {
            'reply': f"You can track your order anytime using your order number at {reverse('shop:track_order')}.",
            'products': [],
            'suggestions': ['Delivery charge?', 'Contact support'],
            'intent': 'track_order',
        }

    if token_set & {'address', 'location', 'contact', 'phone', 'number', 'email', 'whatsapp', 'hours', 'open'} and not product_id:
        # Only trigger if user isn't asking about a specific phone model's specs
        products_all = list(Product.objects.select_related('category').all())
        if not any(_normalize(p.name)[0] in norm_text for p in products_all):
            hours = f" ({settings_obj.opening_hours})" if settings_obj.opening_hours else ""
            return {
                'reply': f"TechMobi is at {settings_obj.shop_address}. Call {settings_obj.shop_phone} or email {settings_obj.shop_email}{hours}.",
                'products': [],
                'suggestions': ['Delivery charge?', 'Payment method?'],
                'intent': 'contact',
            }

    # 3. Budget / Price-range / Ranking queries
    budget = _extract_budget(norm_text)
    if budget and (token_set & {'under', 'below', 'within', 'budget', 'max', 'less', 'cheaper', 'tk', 'taka', 'phone', 'mobile'}):
        matches = list(
            Product.objects.filter(quantity__gt=0, price__lte=budget)
            .select_related('category')
            .order_by('-is_featured', '-price')[:4]
        )
        if matches:
            names = ', '.join(f"{p.name} (Tk {_format_tk(p.discounted_price)})" for p in matches[:3])
            return {
                'reply': f"In-stock options under Tk {_format_tk(budget)}: {names}.",
                'products': [_product_card(p) for p in matches],
                'suggestions': ['Cheapest phone', 'Delivery charge?'],
                'intent': 'budget_filter',
            }
        return {
            'reply': f"No in-stock products found under Tk {_format_tk(budget)} right now.",
            'products': [],
            'suggestions': ['Cheapest phone', 'Show all categories'],
            'intent': 'budget_filter',
        }

    if token_set & {'cheapest', 'cheap', 'lowest', 'budget'} and not budget:
        cheapest = Product.objects.filter(quantity__gt=0).order_by('price').first()
        if cheapest:
            return {
                'reply': f"Our most affordable in-stock item is {cheapest.name} at Tk {_format_tk(cheapest.discounted_price)}.",
                'products': [_product_card(cheapest)],
                'suggestions': [f"{cheapest.name} specs?", 'Featured phones'],
                'intent': 'cheapest',
            }

    if token_set & {'expensive', 'costliest', 'highest', 'flagship', 'premium'}:
        top = Product.objects.filter(quantity__gt=0).order_by('-price').first()
        if top:
            return {
                'reply': f"Our top flagship in stock is {top.name} at Tk {_format_tk(top.discounted_price)}.",
                'products': [_product_card(top)],
                'suggestions': [f"{top.name} specs?", 'Cheapest phone'],
                'intent': 'expensive',
            }

    if token_set & {'discount', 'offer', 'sale', 'deals'} and not product_id:
        discounted = list(Product.objects.filter(quantity__gt=0, discount_percent__gt=0).order_by('-discount_percent')[:4])
        if discounted:
            summary = ', '.join(f"{p.name} ({p.discount_percent}% off)" for p in discounted[:3])
            return {
                'reply': f"Current offers: {summary}.",
                'products': [_product_card(p) for p in discounted],
                'suggestions': ['Featured phones', 'Delivery charge?'],
                'intent': 'discount_list',
            }

    if token_set & {'category', 'categories'}:
        cats = list(Category.objects.values_list('name', flat=True))
        if cats:
            return {
                'reply': f"We have {len(cats)} categories: {', '.join(cats)}.",
                'products': [],
                'suggestions': ['Featured phones', 'In-stock phones'],
                'intent': 'categories',
            }

    if token_set & {'brand', 'brands'}:
        brands = sorted({b for b in Product.objects.values_list('brand', flat=True) if b})
        if brands:
            return {
                'reply': f"Available brands at TechMobi: {', '.join(brands)}.",
                'products': [],
                'suggestions': ['Featured phones', 'Cheapest phone'],
                'intent': 'brands',
            }

    if token_set & {'featured', 'recommend', 'best', 'popular'} and len(_content_tokens(tokens)) <= 2:
        featured = list(Product.objects.filter(quantity__gt=0, is_featured=True)[:4])
        if not featured:
            featured = list(Product.objects.filter(quantity__gt=0)[:4])
        if featured:
            names = ', '.join(f"{p.name} (Tk {_format_tk(p.discounted_price)})" for p in featured[:3])
            return {
                'reply': f"Top picks in stock: {names}.",
                'products': [_product_card(p) for p in featured],
                'suggestions': ['Phones under Tk 30,000', 'Delivery charge?'],
                'intent': 'featured',
            }

    # 4. Product Search & Spec-level Q&A
    all_products = list(Product.objects.select_related('category').all())
    scored = _score_products(norm_text, tokens, all_products)
    spec_intents = _detect_spec_intents(tokens)

    # Check if user is viewing a specific product and didn't name another product strongly
    context_product = None
    if product_id:
        context_product = next((p for p in all_products if p.pk == int(product_id)), None)

    best_product = None
    extra_products = []
    if scored and scored[0][0] >= 2.5:
        best_product = scored[0][1]
        # If query is broad (e.g. a brand name like "Samsung"), return up to 3 matching items
        if len(_content_tokens(tokens)) <= 2 and not spec_intents and len(scored) > 1 and scored[1][0] >= scored[0][0] * 0.75:
            top_group = [p for s, p in scored[:4] if s >= scored[0][0] * 0.65]
            summary = ', '.join(f"{p.name} (Tk {_format_tk(p.discounted_price)})" for p in top_group[:3])
            return {
                'reply': f"Matching products: {summary}.",
                'products': [_product_card(p) for p in top_group],
                'suggestions': [f"{top_group[0].name} specs?", f"{top_group[0].name} stock?"],
                'intent': 'product_list',
            }
        extra_products = [_product_card(best_product)]
    elif context_product is not None:
        best_product = context_product
        extra_products = [_product_card(best_product)]

    if best_product is not None:
        reply = _answer_product_spec(best_product, spec_intents, norm_text)
        return {
            'reply': reply,
            'products': extra_products,
            'suggestions': [
                f"{best_product.name} price?",
                f"{best_product.name} camera & battery?",
                f"{best_product.name} warranty?",
            ],
            'intent': 'product_qa',
        }

    # 5. CMS Pages fallback (Return Policy, About Us, etc.)
    for page in Page.objects.filter(is_published=True):
        p_norm, p_toks = _normalize(f"{page.title} {page.slug}")
        if set(_content_tokens(p_toks)) & set(_content_tokens(tokens)):
            snippet = ' '.join((page.content or '').split())[:140]
            if len(page.content or '') > 140:
                snippet = snippet.rstrip() + '...'
            return {
                'reply': f"{page.title}: {snippet}",
                'products': [],
                'suggestions': ['Delivery charge?', 'Payment method?'],
                'intent': 'page',
            }

    # 6. Polite fallback
    return {
        'reply': "I couldn't find an exact match. Try asking a product name (e.g. 'Samsung Galaxy S24 price'), a budget ('under 25000'), or 'delivery charge'.",
        'products': [],
        'suggestions': ['Featured phones', 'Phones under Tk 25,000', 'Delivery charge?'],
        'intent': 'fallback',
    }
