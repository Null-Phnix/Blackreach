"""
DOM Walker - Extracts interactive elements from the live browser DOM.

Replaces the old BeautifulSoup-based observer for page representation.
Runs JavaScript directly in the browser via page.evaluate() to get
ALL interactive elements with their properties, then assigns numeric
IDs (data-br-id) for reliable re-targeting.
"""

import logging
from typing import Dict, Optional

from blackreach.exceptions import BrowserError

logger = logging.getLogger(__name__)


# JavaScript that walks the DOM and extracts interactive elements.
# Injected into the browser via page.evaluate().
DOM_WALK_JS = """
(config) => {
    const MAX_ELEMENTS = config.maxElements || 200;
    const MAX_TEXT_LEN = config.maxTextLen || 60;
    const MAX_HREF_LEN = config.maxHrefLen || 120;
    const TEXT_SUMMARY_LEN = config.textSummaryLen || 1500;

    // Clean up any previous data-br-id attributes
    document.querySelectorAll('[data-br-id]').forEach(el => {
        el.removeAttribute('data-br-id');
    });

    // Interactive element selectors
    const SELECTORS = [
        'a[href]',
        'button',
        'input:not([type="hidden"])',
        'textarea',
        'select',
        '[role="button"]',
        '[role="link"]',
        '[role="tab"]',
        '[role="menuitem"]',
        '[role="option"]',
        '[role="switch"]',
        '[role="checkbox"]',
        '[role="radio"]',
        '[contenteditable="true"]',
        'summary',
        'details > summary',
        'label[for]',
    ];

    // Visibility check
    function isVisible(el) {
        if (!el || !el.getBoundingClientRect) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
            return false;
        }
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) return false;
        return true;
    }

    // Check if element is in viewport
    function isInViewport(el) {
        const rect = el.getBoundingClientRect();
        return (
            rect.top < window.innerHeight &&
            rect.bottom > 0 &&
            rect.left < window.innerWidth &&
            rect.right > 0
        );
    }

    // Read the live tree without copying field contents, hidden elements or styles
    // into an observation. Stop at the context cap instead of cloning the whole page.
    const omitText = 'script, style, noscript, template, input, textarea, select, ' +
        '[hidden], [aria-hidden="true"], [contenteditable]:not([contenteditable="false"])';
    const omitChrome = 'nav, header, footer, [role="menu"], [role="listbox"], ' +
        '[role="dialog"], .dropdown-menu, .SelectMenu, .select-menu, dialog';

    function suppressed(el, contentOnly) {
        if (el.matches(omitText) || (contentOnly && el.matches(omitChrome))) return true;
        const style = window.getComputedStyle(el);
        return style.display === 'none' || style.visibility === 'hidden' ||
            style.opacity === '0' || style.contentVisibility === 'hidden';
    }

    function readableText(root, cap, contentOnly) {
        for (let ancestor = root; ancestor; ancestor = ancestor.parentElement) {
            if (suppressed(ancestor, contentOnly)) return '';
            if (ancestor.parentElement?.matches('details:not([open])') &&
                ancestor.tagName !== 'SUMMARY') return '';
        }
        let text = '';
        const walker = document.createTreeWalker(
            root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
                acceptNode(node) {
                    if (node.parentElement?.matches('details:not([open])') &&
                        node.nodeName !== 'SUMMARY') return NodeFilter.FILTER_REJECT;
                    if (node.nodeType === Node.TEXT_NODE) return NodeFilter.FILTER_ACCEPT;
                    return suppressed(node, contentOnly) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_SKIP;
                }
            }
        );
        while (text.length < cap && walker.nextNode()) {
            const part = walker.currentNode.nodeValue.replace(/\\s+/g, ' ').trim();
            if (part) text += (text ? ' ' : '') + part.substring(0, cap - text.length);
        }
        return text.substring(0, cap);
    }

    function getText(el) {
        if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
            // Button labels are UI text. Other values may be filled by the user.
            if (['button', 'submit', 'reset'].includes(el.type)) {
                return (el.value || '').substring(0, MAX_TEXT_LEN);
            }
            return (el.placeholder || '').substring(0, MAX_TEXT_LEN);
        }
        if (el.tagName === 'SELECT') {
            const selected = el.options[el.selectedIndex];
            return selected ? selected.text.substring(0, MAX_TEXT_LEN) : '';
        }
        return readableText(el, MAX_TEXT_LEN, false);
    }

    // Get key attributes for an element
    function getAttrs(el) {
        const attrs = {};
        const tag = el.tagName.toLowerCase();

        // Common attributes
        if (el.getAttribute('aria-label')) attrs['aria-label'] = el.getAttribute('aria-label').substring(0, 60);
        if (el.getAttribute('role') && !SELECTORS.some(s => s.includes('role'))) attrs.role = el.getAttribute('role');
        if (el.getAttribute('title')) attrs.title = el.getAttribute('title').substring(0, 60);
        if (el.getAttribute('name')) attrs.name = el.getAttribute('name');

        // Tag-specific attributes
        if (tag === 'a') {
            const href = el.getAttribute('href') || '';
            if (href && href !== '#' && !href.startsWith('javascript:')) {
                attrs.href = href.substring(0, MAX_HREF_LEN);
            }
        }
        if (tag === 'input' || tag === 'textarea') {
            if (el.type) attrs.type = el.type;
            if (el.placeholder) attrs.placeholder = el.placeholder.substring(0, 40);
            if (el.type === 'checkbox' || el.type === 'radio') {
                attrs.checked = el.checked;
            }
        }
        if (tag === 'select') {
            attrs.options = Array.from(el.options).slice(0, 5).map(o => o.text.substring(0, 30));
        }
        if (tag === 'img') {
            if (el.alt) attrs.alt = el.alt.substring(0, 60);
            if (el.src) attrs.src = el.src.substring(0, MAX_HREF_LEN);
        }

        return attrs;
    }

    // Collect all interactive elements
    const allElements = [];
    const seen = new Set();

    for (const selector of SELECTORS) {
        try {
            const elements = document.querySelectorAll(selector);
            for (const el of elements) {
                if (seen.has(el)) continue;
                seen.add(el);

                if (!isVisible(el)) continue;

                const tag = el.tagName.toLowerCase();
                const text = getText(el);
                const attrs = getAttrs(el);

                // Skip empty links (no text, no aria-label, no meaningful href)
                if (tag === 'a' && !text && !attrs['aria-label'] && !attrs.href) continue;
                // Skip empty buttons with no text
                if (tag === 'button' && !text && !attrs['aria-label']) continue;

                allElements.push({
                    el: el,
                    tag: tag,
                    text: text,
                    attrs: attrs,
                    inViewport: isInViewport(el),
                    rect: el.getBoundingClientRect()
                });
            }
        } catch (e) {
            // Skip invalid selectors
        }
    }

    // Determine content priority for each element.
    // Elements inside main content areas get boosted; elements inside
    // nav, dropdowns, dialogs, popups get deprioritized so they don't
    // eat up the element cap on complex pages.
    const mainContent = document.querySelector('main') ||
                        document.querySelector('article') ||
                        document.querySelector('[role="main"]') ||
                        document.querySelector('#content') ||
                        document.querySelector('.content');

    function getContentPriority(item) {
        const el = item.el;
        // Priority 0 (highest): inputs, textareas, search boxes - always important
        if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') {
            return 0;
        }

        // Check if inside a deprioritized container
        const deprioritized = el.closest(
            'nav, [role="navigation"], [role="dialog"], [role="menu"], ' +
            '[role="listbox"], dialog, .dropdown-menu, .popup, .modal, ' +
            '.popover, .SelectMenu, .select-menu, [aria-haspopup] ul, ' +
            'footer'
        );

        // Also deprioritize menu/option role elements themselves
        // (dropdown options that balloon element count)
        const isMenuOption = el.matches(
            '[role="option"], [role="menuitemradio"], [role="menuitemcheckbox"]'
        );

        // Check if inside main content
        const inMain = mainContent && mainContent.contains(el);

        if (isMenuOption || (deprioritized && !inMain)) {
            // Inside nav/dropdown/dialog or a menu option element
            return 3;
        }
        if (inMain) {
            // Inside main content area
            return 1;
        }
        // Neutral - header links, footer links, etc.
        return 2;
    }

    // Score each element
    for (const item of allElements) {
        item.priority = getContentPriority(item);
    }

    // Sort by: priority first, then viewport, then vertical position
    allElements.sort((a, b) => {
        // Primary: content priority (lower = better)
        if (a.priority !== b.priority) return a.priority - b.priority;
        // Secondary: in-viewport first
        if (a.inViewport !== b.inViewport) return a.inViewport ? -1 : 1;
        // Tertiary: vertical position (top to bottom)
        return a.rect.top - b.rect.top;
    });

    const sorted = allElements;
    const viewportEls = allElements.filter(e => e.inViewport);

    // Assign IDs and inject data-br-id
    const elements = [];
    let id = 1;
    for (const item of sorted) {
        if (id > MAX_ELEMENTS) break;

        item.el.setAttribute('data-br-id', String(id));

        const entry = {
            id: id,
            tag: item.tag,
            text: item.text,
            visible: item.inViewport
        };

        // Merge attributes
        Object.assign(entry, item.attrs);

        elements.push(entry);
        id++;
    }

    // Extract page text summary.
    // Try multiple content selectors and pick the one with the
    // cleanest, most relevant text (not dropdown/menu junk).
    let textSummary = '';

    // Priority order for text extraction
    const textCandidates = [
        document.querySelector('[role="main"]'),
        document.querySelector('main'),
        document.querySelector('article'),
        document.querySelector('.content'),
        document.querySelector('#content'),
        document.body,
    ];

    for (const candidate of textCandidates) {
        if (!candidate) continue;
        const text = readableText(candidate, TEXT_SUMMARY_LEN, true);
        // A receipt number or a status line can be the entire useful page.
        if (text && (!textSummary || text.length > 50)) textSummary = text;
        if (text.length > 50) break;
    }

    return {
        elements: elements,
        text_summary: textSummary,
        url: window.location.href,
        title: document.title,
        total_elements: allElements.length,
        visible_elements: viewportEls.length,
        viewport: {
            width: window.innerWidth,
            height: window.innerHeight
        }
    };
}
"""


# Context window size presets
CONTEXT_PRESETS = {
    "small": {"maxElements": 100, "textSummaryLen": 500},    # Ollama local models
    "medium": {"maxElements": 150, "textSummaryLen": 1000},  # GPT-4o-mini, Haiku
    "large": {"maxElements": 200, "textSummaryLen": 6000},   # GPT-4o, Sonnet, Opus, Grok
}


def walk_dom(page, context_size: str = "large", max_elements: Optional[int] = None) -> Dict:
    """Extract all interactive elements from the live browser DOM.

    Runs JavaScript in the page to walk the DOM tree, find all interactive
    elements, assign numeric IDs via data-br-id attributes, and return
    structured data for the LLM.

    Args:
        page: Playwright page object
        context_size: One of "small", "medium", "large" for element/text caps
        max_elements: Override max elements (takes precedence over context_size)

    Returns:
        Dict with:
            - elements: List of element dicts with id, tag, text, attrs
            - text_summary: Page text content summary
            - url: Current page URL
            - title: Page title
            - total_elements: Total interactive elements found
            - visible_elements: Elements currently in viewport
    """
    preset = CONTEXT_PRESETS.get(context_size, CONTEXT_PRESETS["large"])
    config = {
        "maxElements": max_elements or preset["maxElements"],
        "maxTextLen": 60,
        "maxHrefLen": 120,
        "textSummaryLen": preset["textSummaryLen"],
    }

    try:
        result = page.evaluate(DOM_WALK_JS, config)
        # Validate result is a proper dict (not a Mock or other unexpected type)
        if not isinstance(result, dict) or "elements" not in result:
            return _empty_result(page)
        return result
    except Exception as e:
        logger.error("DOM walk failed: %s", e)
        return _empty_result(page, error=str(e))


# The whole page for a program, where DOM_WALK_JS is cut to fit a model's prompt.
# An expression, not a function: StarSearch does not call a function for us.
PAGE_CONTENT_JS = r"""
(() => {
    const shown = el => el.checkVisibility({visibilityProperty: true});
    const clean = text => (text || '').replace(/\s+/g, ' ').trim();
    const absolute = address => {
        try {
            return new URL(address, document.baseURI).href;
        } catch (e) {
            return '';
        }
    };

    const links = [];
    for (const el of document.querySelectorAll('a[href]')) {
        const target = el.getAttribute('href').trim();
        const href = absolute(target);
        if (!shown(el) || !target || target === '#' || !href || href.startsWith('javascript:')) continue;
        // A link in an SVG has no innerText.
        const text = clean(el.innerText ?? el.textContent) || clean(el.getAttribute('aria-label'));
        links.push({text: text, href: href});
    }

    const images = [];
    for (const el of document.querySelectorAll('img')) {
        const src = el.currentSrc || el.src;
        if (shown(el) && src) images.push({src: src, alt: clean(el.alt)});
    }

    // An XML document has no body. innerText of a body that is not rendered
    // would be its scripts and styles.
    const body = document.body;
    const text = !body ? document.documentElement.textContent
        : body.checkVisibility() ? body.innerText : '';
    return {text: text.trim(), links: links, images: images};
})()
"""


def read_page_content(page) -> Dict:
    """Read the text, links and images a page shows, without the walk's caps.

    Works on a Playwright page and on StarSearch's page shim. Frames and shadow
    roots are not read.

    Returns:
        Dict with:
            - text: The rendered text, with its line breaks
            - links: List of {text, href}, href whole and absolute
            - images: List of {src, alt}, src whole and absolute

    Raises:
        BrowserError: If the page shows no text, no links and no images. A
            failed read raises the browser's own error.
    """
    content = page.evaluate(PAGE_CONTENT_JS)
    if not isinstance(content, dict) or not any(content.values()):
        raise BrowserError("Nothing could be read: the page shows no text, links or images")
    return content


def _empty_result(page=None, error: str = "") -> Dict:
    """Return an empty DOM walk result."""
    url = ""
    try:
        url = page.url if page else ""
    except Exception:
        pass
    result = {
        "elements": [],
        "text_summary": "",
        "url": url,
        "title": "",
        "total_elements": 0,
        "visible_elements": 0,
    }
    if error:
        result["error"] = error
    return result


def format_elements(dom_result: Dict, context_size: str = "large") -> str:
    """Format DOM walker results into a string for the LLM prompt.

    Produces output like:
        [1] <input type="search" placeholder="Search Wikipedia">
        [2] <button> "Search"
        [3] <a href="/wiki/Main_Page"> "Main page"

    Args:
        dom_result: Output from walk_dom()
        context_size: Controls element cap

    Returns:
        Formatted string of interactive elements
    """
    elements = dom_result.get("elements", [])
    if not isinstance(elements, list):
        return "No interactive elements found on this page."

    total_raw = dom_result.get("total_elements", len(elements))
    try:
        total = int(total_raw)
    except (ValueError, TypeError):
        total = len(elements)

    if not elements:
        return "No interactive elements found on this page."

    preset = CONTEXT_PRESETS.get(context_size, CONTEXT_PRESETS["large"])
    max_show = preset["maxElements"]
    elements = elements[:max_show]

    lines = []
    for el in elements:
        line = _format_single_element(el)
        if line:
            lines.append(line)

    # Footer with count
    shown = len(lines)
    if total > shown:
        lines.append(f"\n({shown} of {total} interactive elements shown)")
    else:
        lines.append(f"\n({shown} interactive elements)")

    return "\n".join(lines)


def _format_single_element(el: Dict) -> str:
    """Format a single element dict into a display string."""
    eid = el.get("id", "?")
    tag = el.get("tag", "?")
    text = el.get("text", "")

    # Build attribute string
    attr_parts = []

    # Type for inputs
    if el.get("type"):
        attr_parts.append(f'type="{el["type"]}"')

    # Href for links
    if el.get("href"):
        href = el["href"]
        if len(href) > 80:
            href = href[:77] + "..."
        attr_parts.append(f'href="{href}"')

    # Placeholder for inputs
    if el.get("placeholder"):
        attr_parts.append(f'placeholder="{el["placeholder"]}"')

    # Aria-label if no text
    if not text and el.get("aria-label"):
        attr_parts.append(f'aria-label="{el["aria-label"]}"')

    # Name for inputs
    if el.get("name") and tag in ("input", "textarea", "select"):
        attr_parts.append(f'name="{el["name"]}"')

    # Checked state
    if el.get("checked") is True:
        attr_parts.append("checked")

    # Build the line
    attrs_str = " " + " ".join(attr_parts) if attr_parts else ""
    text_str = f' "{text}"' if text else ""

    return f"[{eid}] <{tag}{attrs_str}>{text_str}"


def format_text_summary(dom_result: Dict, context_size: str = "large") -> str:
    """Format the page text summary for the LLM prompt.

    Args:
        dom_result: Output from walk_dom()
        context_size: Controls text length cap

    Returns:
        Formatted text summary string
    """
    text = dom_result.get("text_summary", "")
    if not text or not isinstance(text, str):
        return "(No readable text content on this page)"

    preset = CONTEXT_PRESETS.get(context_size, CONTEXT_PRESETS["large"])
    max_len = preset["textSummaryLen"]

    text = text[:max_len]
    if len(dom_result.get("text_summary", "")) > max_len:
        text += "..."

    return text


def debug_html(html: str) -> dict:
    """Debug helper to understand what's in the HTML.

    Returns statistics about the HTML structure — used as a fallback
    when the DOM walker finds no interactive elements (e.g. SPA or
    challenge pages).
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")

    raw_links = len(soup.find_all("a", href=True))
    raw_buttons = len(soup.find_all(["button", "input"]))
    raw_inputs = len(soup.find_all(["input", "textarea", "select"]))
    raw_divs = len(soup.find_all("div"))
    raw_text = len(soup.get_text(strip=True))

    html_lc = html.lower()
    has_react = "react" in html_lc or "data-reactroot" in html
    has_vue = "vue" in html_lc or "data-v-" in html
    has_angular = "ng-" in html or "angular" in html_lc

    empty_root = False
    empty_app = False
    root = soup.find("div", id="root")
    app = soup.find("div", id="app")
    if root and not root.get_text(strip=True):
        empty_root = True
    if app and not app.get_text(strip=True):
        empty_app = True

    has_challenge = any(p in html_lc for p in [
        "ddos-guard", "cloudflare", "checking your browser", "please wait"
    ])

    return {
        "html_length": len(html),
        "text_length": raw_text,
        "raw_links": raw_links,
        "raw_buttons": raw_buttons,
        "raw_inputs": raw_inputs,
        "raw_divs": raw_divs,
        "is_spa": has_react or has_vue or has_angular,
        "spa_framework": (
            "React" if has_react else ("Vue" if has_vue else ("Angular" if has_angular else None))
        ),
        "empty_root": empty_root or empty_app,
        "is_challenge_page": has_challenge,
        "has_meaningful_content": raw_text > 200 and (raw_links > 3 or raw_inputs > 0),
    }
