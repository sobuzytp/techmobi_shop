(function () {
    'use strict';

    function getProductIdFromUrl() {
        var match = window.location.pathname.match(/^\/products\/(\d+)\/?$/);
        return match ? parseInt(match[1], 10) : null;
    }

    function escapeHtml(text) {
        var div = document.createElement('div');
        div.textContent = text == null ? '' : String(text);
        return div.innerHTML;
    }

    function createBotController(opts) {
        var messagesEl = opts.messagesEl;
        var formEl = opts.formEl;
        var inputEl = opts.inputEl;
        var suggestionsEl = opts.suggestionsEl;
        var askUrl = opts.askUrl;
        var csrfToken = opts.csrfToken;
        var productId = getProductIdFromUrl();
        var history = [];
        var isSending = false;

        function scrollBottom() {
            messagesEl.scrollTop = messagesEl.scrollHeight;
        }

        function appendMessage(role, text, products) {
            var wrap = document.createElement('div');
            wrap.className = 'tm-msg tm-msg-' + role;

            var bubble = document.createElement('div');
            bubble.className = 'tm-bubble';
            bubble.textContent = text;
            wrap.appendChild(bubble);

            if (products && products.length) {
                var cards = document.createElement('div');
                cards.className = 'tm-product-cards';
                products.forEach(function (p) {
                    var a = document.createElement('a');
                    a.href = p.url;
                    a.className = 'tm-mini-card';
                    var imgHtml = p.image
                        ? '<img src="' + escapeHtml(p.image) + '" alt="' + escapeHtml(p.name) + '">'
                        : '<div class="tm-mini-placeholder"><i class="bi bi-phone"></i></div>';
                    var stockBadge = p.in_stock
                        ? '<span class="text-success">In stock</span>'
                        : '<span class="text-danger">Out of stock</span>';
                    a.innerHTML =
                        imgHtml +
                        '<div class="tm-mini-info">' +
                        '<div class="tm-mini-name">' + escapeHtml(p.name) + '</div>' +
                        '<div class="tm-mini-meta"><strong>Tk ' + escapeHtml(p.price) + '</strong> &middot; ' + stockBadge + '</div>' +
                        '</div>';
                    cards.appendChild(a);
                });
                wrap.appendChild(cards);
            }

            messagesEl.appendChild(wrap);
            scrollBottom();
        }

        function appendTyping() {
            var wrap = document.createElement('div');
            wrap.className = 'tm-msg tm-msg-bot tm-typing-wrap';
            wrap.innerHTML = '<div class="tm-bubble tm-typing"><span></span><span></span><span></span></div>';
            messagesEl.appendChild(wrap);
            scrollBottom();
            return wrap;
        }

        function renderSuggestions(items) {
            if (!suggestionsEl) return;
            suggestionsEl.innerHTML = '';
            (items || []).forEach(function (label) {
                var btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'tm-chip';
                btn.textContent = label;
                btn.addEventListener('click', function () {
                    sendQuestion(label);
                });
                suggestionsEl.appendChild(btn);
            });
        }

        function sendQuestion(text) {
            var q = (text || '').trim();
            if (!q || isSending) return;
            isSending = true;
            inputEl.value = '';
            appendMessage('user', q);
            var typingEl = appendTyping();

            fetch(askUrl, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken
                },
                body: JSON.stringify({
                    message: q,
                    product_id: productId,
                    history: history.slice(-6)
                })
            })
                .then(function (res) { return res.json(); })
                .then(function (data) {
                    if (typingEl && typingEl.parentNode) typingEl.parentNode.removeChild(typingEl);
                    if (data.error) {
                        appendMessage('bot', data.error);
                    } else {
                        history.push({ role: 'user', text: q });
                        history.push({ role: 'bot', text: data.reply || '' });
                        appendMessage('bot', data.reply, data.products || []);
                        if (data.suggestions) renderSuggestions(data.suggestions);
                    }
                })
                .catch(function () {
                    if (typingEl && typingEl.parentNode) typingEl.parentNode.removeChild(typingEl);
                    appendMessage('bot', 'Connection error. Please try again.');
                })
                .finally(function () {
                    isSending = false;
                });
        }

        formEl.addEventListener('submit', function (e) {
            e.preventDefault();
            sendQuestion(inputEl.value);
        });

        // Initial greeting & context-aware suggestions
        var initialSuggestions = productId
            ? ['Price & stock?', 'Camera & battery?', 'Warranty?']
            : ['Featured phones', 'Phones under Tk 25,000', 'Delivery charge?'];
        renderSuggestions(initialSuggestions);

        return {
            sendQuestion: sendQuestion,
            clear: function () {
                history = [];
                messagesEl.innerHTML = '';
                appendMessage('bot', "Hi, I'm Piku! Ask me anything about TechMobi products, prices, specs, or delivery.");
                renderSuggestions(initialSuggestions);
            }
        };
    }

    document.addEventListener('DOMContentLoaded', function () {
        // 1. Floating chat widget (on every page except /assistant/)
        var widget = document.getElementById('tm-chat-widget');
        if (widget && !document.getElementById('tm-assistant-page')) {
            var toggleBtn = document.getElementById('tm-chat-toggle');
            var closeBtn = document.getElementById('tm-chat-close');
            var clearBtn = document.getElementById('tm-chat-clear');
            var panel = document.getElementById('tm-chat-panel');

            var ctrl = createBotController({
                messagesEl: document.getElementById('tm-chat-messages'),
                formEl: document.getElementById('tm-chat-form'),
                inputEl: document.getElementById('tm-chat-input'),
                suggestionsEl: document.getElementById('tm-chat-suggestions'),
                askUrl: widget.dataset.askUrl,
                csrfToken: widget.dataset.csrf
            });

            function setOpen(open) {
                panel.classList.toggle('d-none', !open);
                toggleBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
                if (open) {
                    setTimeout(function () {
                        document.getElementById('tm-chat-input').focus();
                    }, 50);
                }
            }

            toggleBtn.addEventListener('click', function () {
                setOpen(panel.classList.contains('d-none'));
            });
            closeBtn.addEventListener('click', function () {
                setOpen(false);
            });
            clearBtn.addEventListener('click', function () {
                ctrl.clear();
            });
        }

        // 2. Full-page AI Assistant (/assistant/)
        var page = document.getElementById('tm-assistant-page');
        if (page) {
            var pageCtrl = createBotController({
                messagesEl: document.getElementById('tm-page-messages'),
                formEl: document.getElementById('tm-page-form'),
                inputEl: document.getElementById('tm-page-input'),
                suggestionsEl: document.getElementById('tm-page-suggestions'),
                askUrl: page.dataset.askUrl,
                csrfToken: page.dataset.csrf
            });
            var pageClear = document.getElementById('tm-page-clear');
            if (pageClear) {
                pageClear.addEventListener('click', function () {
                    pageCtrl.clear();
                });
            }
        }
    });
})();
