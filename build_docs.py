#!/usr/bin/env python3
"""Build the offline HTML documentation from the project's text sources.

Re-run any time the sources change:

    python3 "docs_html/build_docs.py"

Sources (paths relative to the project root, the folder above docs_html/):
    Features.txt                             -> features.html, commands.html
    features_dev.txt                         -> dev/features_dev.html
    (everything for the dev build goes to dev/; the release pages work without that folder)
    HUD_vscripting.txt                       -> hud_vscripting.html
    pc_port/crossplay/kit/crossplay_guide.html,
    pc_port/INSTALL.md, pc_port/CROSSPLAY.md,
    pc_port/windows ship/README.txt,
    pc_port/release/*/README*.txt            -> crossplay.html
    pc_port/FEATURES_PC.md                   -> dev/pc_features.html
    console_commands.html                    -> copied as dev/console_commands.html
    entity definitions (ENTITIES below, written from the Features.txt text and the
    pc_port/server + vscript_port/patches sources) -> entities/*.html

The txt parser keeps every line of the sources: headings, "name  // description" entries,
bullets, prose and indented code/tables. Nothing is dropped; lines it cannot classify are
shown verbatim. Personal data (home paths, XUIDs, a gamertag in the crossplay guide) is
replaced with placeholders. The script ends with a verification pass (HTML balance + every
internal link/anchor) and exits non-zero when it finds a problem.
"""
import glob
import html
import json
import os
import re
import shutil
import sys
import time
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PC = os.path.join(ROOT, 'pc_port')

SRC = {
    'features': os.path.join(ROOT, 'Features.txt'),
    'dev': os.path.join(ROOT, 'features_dev.txt'),
    'hud': os.path.join(ROOT, 'HUD_vscripting.txt'),
    'guide': os.path.join(PC, 'crossplay', 'kit', 'crossplay_guide.html'),
    'install': os.path.join(PC, 'INSTALL.md'),
    'crossplay': os.path.join(PC, 'CROSSPLAY.md'),
    'pcfeat': os.path.join(PC, 'FEATURES_PC.md'),
    'winreadme': os.path.join(PC, 'windows ship', 'README.txt'),
    'cmdlist': os.path.join(ROOT, 'console_commands.html'),
}
RELEASE_READMES = os.path.join(PC, 'release', '*', 'README*.txt')

WARNINGS = []


def warn(msg):
    WARNINGS.append(msg)
    print('WARNING:', msg)


def read(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read().replace('\r\n', '\n').replace('\t', '    ')
    except OSError:
        warn('source missing: ' + os.path.relpath(path, ROOT))
        return None


# ----------------------------------------------------------------------------- privacy
def redact(s):
    """Remove personal data from source text (plain text, before escaping)."""
    s = re.sub(r'/home/[^/\s`"\']+', '~', s)
    s = re.sub(r'[\w.+-]+@[\w-]+\.[\w.]+[a-z]', '[email removed]', s)

    def xuids(m):
        n = len(re.findall(r'2535\d{12}', m.group(0)))
        return '[%d XUID%s - see features_dev.txt]' % (n, 's' if n > 1 else '')
    s = re.sub(r'2535\d{12}(?:,\s*2535\d{12})*', xuids, s)
    # a gamertag typed as an example in the crossplay guide
    s = re.sub(r'(\bname )(?!unnamed\b|<)([A-Za-z][A-Za-z0-9]{2,15})(?=\s*;)', r'\1<gamertag>', s)
    s = re.sub(r'(xbox_names\s+"[^"=]*=)([^",<]+)', r'\1<gamertag>', s)
    s = re.sub(r'\b192\.168\.\d{1,3}\.\d{1,3}(?=\s*=)', '192.168.x.y', s)
    return s


# ----------------------------------------------------------------------------- helpers
def esc(s):
    return html.escape(s, quote=False)


def attr(s):
    return html.escape(s, quote=True)


def inline_txt(s):
    """Escape text from a .txt source; `backticks` become code."""
    s = esc(s)
    return re.sub(r'`([^`\n]+)`', r'<code>\1</code>', s)


def slugify(s):
    s = re.sub(r'<[^>]+>', '', s).lower()
    s = re.sub(r'[^a-z0-9]+', '-', s).strip('-')
    return s[:60] or 'x'


class Ids:
    def __init__(self):
        self.used = set()

    def make(self, base):
        base = slugify(base)
        i, out = 1, base
        while out in self.used:
            i += 1
            out = '%s-%d' % (base, i)
        self.used.add(out)
        return out


BADGE_RULES = [
    (r'\bxbox only\b|\b360 only\b|\(xbox only', 'xbox', 'Xbox only'),
    (r'\bpc[- ]only\b', 'pc', 'PC only'),
    (r'\(cheat\)', 'cheat', 'cheat'),
    (r'\bdev build\b|\bdev[- ]only\b|\(dev only\)', 'dev', 'dev build'),
    (r'patched players only', 'patched', 'patched players only'),
    (r'\(stock bug', 'fix', 'stock bug fix'),
    (r'experimental|not deployed|hw-untested', 'exp', 'experimental'),
]


def badges(text, date=True):
    out = []
    low = text.lower()
    for rx, cls, label in BADGE_RULES:
        if re.search(rx, low):
            out.append((cls, label))
    if date:
        m = re.search(r'\((20\d\d-\d\d-\d\d)', text[:200])
        if m:
            out.append(('date', m.group(1)))
    return out


def badge_html(bs):
    return ''.join('<span class="badge b-%s">%s</span>' % (c, esc(l)) for c, l in bs)


# ----------------------------------------------------------------------------- txt parser
def is_rule(line, ch):
    s = line.strip()
    return len(s) >= 10 and set(s) == {ch}


def shape(key):
    s = re.sub(r'[A-Za-z]+', 'a', key)
    return re.sub(r'\d+', '9', s)


def open_state(text):
    t = text.rstrip()
    if t.count('(') > t.count(')'):
        return True
    return t.endswith((',', '/', ':', '(', '-'))


LIST_START = re.compile(r'^(?:[-*]\s|\d+[.)]\s|<|\$|self |level |\.|[A-Z_]{3,}\s)')


def join_fragments(frags):
    """frags = [(indent, text)] -> HTML; hard-wrapped lines are joined, deliberate breaks kept."""
    frags = [(i, t) for i, t in frags]
    if not frags:
        return ''
    cont = [i for i, t in frags[1:] if t.strip()]
    base = min(cont) if cont else 0
    out = inline_txt(frags[0][1].strip())
    prev = frags[0][1].rstrip()
    prev_len = len(frags[0][1]) + frags[0][0]
    for idx, (ind, t) in enumerate(frags[1:]):
        if not t.strip():
            out += '<br>'
            prev, prev_len = '', 0
            continue
        extra = ind - base
        brk = (extra > 0 or prev_len < 60 or prev.endswith((':', ';')) or
               (re.search(r'[a-z]$', prev) and re.match(r'^[A-Z][a-z]+\b', t.strip())
                and not re.search(r'\b(?:the|a|an|of|to|in|on|and|or|with|for|from|by|as|at)$', prev)) or
               bool(re.match(r'^(?:[-*]\s|\d+[.)]\s)', t.strip())))
        piece = inline_txt(t.strip())
        if brk:
            out += '<br>' + ('&nbsp;' * max(0, extra)) + piece
        else:
            out += ' ' + piece
        prev = t.rstrip()
        prev_len = len(t) + ind
    return out


class Entry:
    def __init__(self, key, frag, line_no):
        self.keys = [key]
        self.frags = [frag] if frag is not None else []
        self.default = None
        self.line = line_no
        self.anchor = None

    @property
    def key(self):
        return ' / '.join(k for k in self.keys if k)

    def text(self):
        return ' '.join(t.strip() for _, t in self.frags)


def parse_txt(text, cvar_sections=()):
    """Return a list of nodes:
       ('h', level, title, subtitle, line)
       ('entries', [Entry])      ('p', [(indent, text)])   ('pre', [lines])
       ('ul', [(level, [(indent,text)])])    ('note', [lines])
    """
    lines = text.split('\n')
    n = len(lines)
    nodes = []
    i = 0
    state = {'entries': None, 'entry_open': False, 'prev_keyline': False,
             'pre': None, 'p': None, 'ul': None, 'note': None, 'section': ''}

    def close(except_=()):
        for k in ('entries', 'pre', 'p', 'ul', 'note'):
            if k in except_:
                continue
            if state[k] is not None:
                if k == 'entries':
                    nodes.append(('entries', state[k]))
                else:
                    nodes.append((k, state[k]))
                state[k] = None
        if 'entries' not in except_:
            state['entry_open'] = False
            state['prev_keyline'] = False

    def in_cvar_section():
        return any(c in state['section'].upper() for c in cvar_sections)

    def add_entry(key, frag, ln):
        close(except_=('entries',))
        if state['entries'] is None:
            state['entries'] = []
        key = key.rstrip()
        e = Entry(key, frag, ln)
        if in_cvar_section():
            m = re.match(r'^(.*?)(\s{2,}|\s)\[([^\]]*)\]$', key)
            if m and (len(m.group(2)) >= 2 or re.match(r'^[\d.\s]+$', m.group(3))):
                e.keys = [m.group(1).rstrip()]
                e.default = m.group(3)
        state['entries'].append(e)
        state['entry_open'] = True
        state['prev_keyline'] = True
        return e

    while i < n:
        line = lines[i]
        s = line.strip()
        # ---------------- headings
        if is_rule(line, '=') or is_rule(line, '-'):
            ch = s[0]
            if i + 2 < n and lines[i + 1].strip() and not is_rule(lines[i + 1], ch) and is_rule(lines[i + 2], ch):
                close()
                title = lines[i + 1].strip()
                parts = re.split(r'\s{3,}', title, maxsplit=1)
                sub = parts[1] if len(parts) > 1 and ch == '-' else ''
                title = parts[0] if sub else title
                nodes.append(('h', 1 if ch == '=' else 2, title, sub, i + 1))
                state['section'] = title
                i += 3
                continue
            close()      # a stray rule
            i += 1
            continue
        if s and i + 1 < n and (is_rule(lines[i + 1], '-') or is_rule(lines[i + 1], '=')) \
                and len(lines[i + 1].strip()) >= min(len(s) * 0.6, 40) and '//' not in s:
            close()
            ch = lines[i + 1].strip()[0]
            nodes.append(('h', 1 if ch == '=' else 2, s, '', i + 1))
            if ch == '=':
                state['section'] = s
            i += 2
            continue
        if not s:
            close(except_=('entries',))
            state['entry_open'] = False
            state['prev_keyline'] = False
            if state['pre'] is not None:
                pass
            i += 1
            continue
        indent = len(line) - len(line.lstrip(' '))
        # ---------------- comment-only line
        if s.startswith('//'):
            raw = line.lstrip(' ')[2:]
            if indent > 4 and state['entry_open'] and state['entries']:
                e = state['entries'][-1]
                e.frags.append((len(raw) - len(raw.lstrip(' ')), raw.strip()))
                state['prev_keyline'] = False
                i += 1
                continue
            if indent >= 4 and state['pre'] is not None:
                state['pre'].append(line)
                i += 1
                continue
            close(except_=('note',))
            if state['note'] is None:
                state['note'] = []
            state['note'].append(line[indent:])
            i += 1
            continue
        mc = re.search(r'(?<![:/])//', line)
        cpos = mc.start() if mc else -1
        has_comment = cpos > indent
        # ---------------- entry-ish line (key // description)
        if has_comment and (indent <= 3 or (indent <= 8 and state['entry_open'] and cpos >= 16)):
            key = line[:cpos].strip()
            raw = line[cpos + 2:]
            frag = (len(raw) - len(raw.lstrip(' ')), raw.strip())
            if state['entry_open'] and state['entries'] and state['prev_keyline']:
                e = state['entries'][-1]
                indented = raw.startswith('  ')
                if indented and (open_state(e.text()) or shape(key) == shape(e.keys[-1])):
                    e.keys.append(key)
                    e.frags.append(frag)
                    i += 1
                    continue
            add_entry(key, frag, i + 1)
            i += 1
            continue
        # ---------------- key-only line followed by a description continuation
        if indent <= 3 and not s.startswith('- ') and i + 1 < n:
            nxt = lines[i + 1]
            nind = len(nxt) - len(nxt.lstrip(' '))
            if nxt.strip().startswith('//') and nind > 4:
                e = add_entry(s, None, i + 1)
                state['prev_keyline'] = False
                i += 1
                continue
        # ---------------- bullets
        m = re.match(r'^(\s*)([-*])\s+(.*)$', line)
        if m and indent <= 6:
            close(except_=('ul',))
            if state['ul'] is None:
                state['ul'] = []
            state['ul'].append([1 if indent < 2 else 2, [(indent, m.group(3))]])
            i += 1
            continue
        if state['ul'] is not None and indent > 0:
            state['ul'][-1][1].append((indent, s))
            i += 1
            continue
        # ---------------- deeper-indented continuation of a prose block (column-aligned text)
        if indent > 4 and state['p'] is not None:
            state['p'].append((indent, line.rstrip()[indent:]))
            i += 1
            continue
        # ---------------- indented block -> pre
        if indent >= 4:
            close(except_=('pre',))
            if state['pre'] is None:
                state['pre'] = []
            state['pre'].append(line)
            i += 1
            continue
        # ---------------- prose
        close(except_=('p',))
        if state['p'] is None:
            state['p'] = []
        state['p'].append((indent, s))
        i += 1
    close()
    return nodes


def dedent(lines):
    ind = min((len(l) - len(l.lstrip(' ')) for l in lines if l.strip()), default=0)
    return [l[ind:] for l in lines]


def render_nodes(nodes, ids, page, toc, index, skip_first_title=True, h_offset=1, entry_table_cls=''):
    """Nodes -> HTML. toc collects (level, id, title); index collects search entries."""
    out = []
    first_title = None
    open_section = False
    cur_section_title = ''
    for k, node in enumerate(nodes):
        kind = node[0]
        if kind == 'h':
            _, level, title, sub, ln = node
            if skip_first_title and first_title is None and k == 0:
                first_title = title
                continue
            hid = ids.make(title)
            tag = 'h%d' % min(6, level + h_offset)
            if level == 1:
                if open_section:
                    out.append('</section>')
                out.append('<section class="sec" id="%s">' % hid)
                open_section = True
                cur_section_title = title
            sub_html = ' <span class="hsub">%s</span>' % inline_txt(sub) if sub else ''
            out.append('<%s id="%s-h">%s%s <a class="hl" href="#%s" title="Link to this section">#</a></%s>'
                       % (tag, hid, inline_txt(redact(title)), sub_html, hid, tag) if level == 1 else
                       '<%s id="%s">%s%s <a class="hl" href="#%s" title="Link to this section">#</a></%s>'
                       % (tag, hid, inline_txt(redact(title)), sub_html, hid, tag))
            toc.append((level, hid, title))
            index.append({'t': title, 'u': '%s#%s' % (page, hid), 'x': sub})
            continue
        if kind == 'entries':
            entries = node[1]
            has_def = any(e.default is not None for e in entries)
            out.append('<table class="entries %s"><thead><tr><th>Name</th>%s<th>Description</th></tr></thead><tbody>'
                       % (entry_table_cls, '<th>Default</th>' if has_def else ''))
            for e in entries:
                e.anchor = ids.make('e-' + e.key)
                keyhtml = '<br>'.join('<code>%s</code>' % esc(redact(kk)) for kk in e.keys if kk)
                desc = join_fragments([(i, redact(t)) for i, t in e.frags])
                bs = badges(e.key + ' ' + e.text())
                out.append('<tr class="entry" id="%s"><td class="key">%s <a class="hl" href="#%s">#</a></td>%s'
                           '<td class="desc">%s%s</td></tr>'
                           % (e.anchor, keyhtml, e.anchor,
                              ('<td class="def">%s</td>' % (('<code>%s</code>' % esc(e.default)) if e.default else '')) if has_def else '',
                              badge_html(bs) + (' ' if bs else ''), desc))
                index.append({'t': e.key, 'u': '%s#%s' % (page, e.anchor), 'x': e.text()[:180],
                              's': cur_section_title})
            out.append('</tbody></table>')
            continue
        if kind == 'p':
            frags = node[1]
            if any(i >= 6 for i, _ in frags) or any(re.search(r'\S {3,}\S', t) for _, t in frags):
                base = min(i for i, _ in frags)
                out.append('<pre class="txtblock">%s</pre>' % inline_txt(redact('\n'.join(' ' * (i - base) + t for i, t in frags))))
            else:
                out.append('<p class="txt">%s</p>' % join_fragments([(i, redact(t)) for i, t in frags]))
            continue
        if kind == 'note':
            out.append('<div class="note"><pre>%s</pre></div>' % esc(redact('\n'.join(node[1]))))
            continue
        if kind == 'pre':
            out.append('<pre class="code">%s</pre>' % esc(redact('\n'.join(dedent(node[1])))))
            continue
        if kind == 'ul':
            out.append('<ul class="txt">')
            depth = 1
            for level, frags in node[1]:
                while depth < level:
                    out.append('<ul>')
                    depth += 1
                while depth > level:
                    out.append('</ul>')
                    depth -= 1
                out.append('<li>%s</li>' % join_fragments([(i, redact(t)) for i, t in frags]))
            while depth > 1:
                out.append('</ul>')
                depth -= 1
            out.append('</ul>')
            continue
    if open_section:
        out.append('</section>')
    return '\n'.join(out), first_title


# ----------------------------------------------------------------------------- markdown
def md_inline(s, link_map=None):
    s = redact(s)
    codes = []

    def keep(m):
        codes.append('<code>%s</code>' % esc(m.group(1)))
        return '\x00%d\x00' % (len(codes) - 1)
    s = re.sub(r'`([^`]+)`', keep, s)
    s = esc(s)
    s = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', s)
    s = re.sub(r'(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])', r'<i>\1</i>', s)

    def link(m):
        text, url = m.group(1), m.group(2)
        if url.startswith('http'):
            return '<a href="%s">%s</a>' % (attr(url), text)
        if link_map and url in link_map:
            return '<a href="%s">%s</a>' % (attr(link_map[url]), text)
        return '%s (<code>%s</code>)' % (text, esc(url))
    s = re.sub(r'\[([^\]]+)\]\(([^)\s]+)\)', link, s)
    s = re.sub(r'(?<!["=>])(https?://[^\s<)]+)', r'<a href="\1">\1</a>', s)
    s = re.sub('\x00(\\d+)\x00', lambda m: codes[int(m.group(1))], s)
    return s


def split_row(line):
    line = line.strip()
    if line.startswith('|'):
        line = line[1:]
    if line.endswith('|') and not line.endswith('\\|'):
        line = line[:-1]
    cells, cur, in_code = [], '', False
    i = 0
    while i < len(line):
        c = line[i]
        if c == '\\' and i + 1 < len(line) and line[i + 1] == '|':
            cur += '|'
            i += 2
            continue
        if c == '`':
            in_code = not in_code
        if c == '|' and not in_code:
            cells.append(cur.strip())
            cur = ''
        else:
            cur += c
        i += 1
    cells.append(cur.strip())
    return cells


def md_to_html(text, ids, page, toc, index, h_offset=0, toc_max=3, link_map=None, id_prefix=''):
    lines = text.split('\n')
    out = []
    i, n = 0, len(lines)
    para = []
    lst = []          # stack of [indent, tag]
    li_open = []

    def flush_para():
        if para:
            out.append('<p>%s</p>' % md_inline(' '.join(para), link_map))
            para.clear()

    def close_lists(to_indent=-1):
        while lst and lst[-1][0] > to_indent:
            out.append('</li></%s>' % lst[-1][1])
            lst.pop()

    while i < n:
        line = lines[i]
        s = line.strip()
        ind = len(line) - len(line.lstrip(' '))
        if s.startswith('```'):
            flush_para()
            j = i + 1
            code = []
            while j < n and not lines[j].strip().startswith('```'):
                code.append(lines[j])
                j += 1
            block = '<pre class="code">%s</pre>' % esc(redact('\n'.join(dedent(code))))
            if lst and ind <= lst[-1][0]:
                close_lists(ind - 1)
            out.append(block)
            i = j + 1
            continue
        m = re.match(r'^(#{1,6})\s+(.*)$', s) if ind == 0 else None
        if m:
            flush_para()
            close_lists()
            level = len(m.group(1))
            title = m.group(2).strip()
            hid = ids.make(id_prefix + title)
            tag = 'h%d' % min(6, level + h_offset)
            out.append('<%s id="%s">%s <a class="hl" href="#%s">#</a></%s>' % (tag, hid, md_inline(title, link_map), hid, tag))
            if level <= toc_max:
                toc.append((level, hid, re.sub(r'[`*]', '', title)))
            index.append({'t': re.sub(r'[`*]', '', title), 'u': '%s#%s' % (page, hid), 'x': ''})
            i += 1
            continue
        if s.startswith('|') and i + 1 < n and re.match(r'^\s*\|?\s*:?-{2,}', lines[i + 1]):
            flush_para()
            close_lists()
            head = split_row(s)
            rows = []
            j = i + 2
            while j < n and lines[j].strip().startswith('|'):
                rows.append(split_row(lines[j]))
                j += 1
            out.append('<div class="tablewrap"><table class="md"><thead><tr>%s</tr></thead><tbody>' %
                       ''.join('<th>%s</th>' % md_inline(c, link_map) for c in head))
            for r in rows:
                r = r + [''] * (len(head) - len(r))
                out.append('<tr>%s</tr>' % ''.join('<td>%s</td>' % md_inline(c, link_map) for c in r))
            out.append('</tbody></table></div>')
            i = j
            continue
        if re.match(r'^-{3,}$', s) and ind == 0:
            flush_para()
            close_lists()
            out.append('<hr>')
            i += 1
            continue
        m = re.match(r'^(\s*)([-*+]|\d+\.)\s+(.*)$', line)
        if m:
            flush_para()
            tag = 'ol' if m.group(2)[0].isdigit() else 'ul'
            if not lst or ind > lst[-1][0]:
                out.append('<%s>' % tag)
                lst.append([ind, tag])
            else:
                close_lists(ind)
                if not lst or ind > lst[-1][0]:
                    out.append('<%s>' % tag)
                    lst.append([ind, tag])
                else:
                    out.append('</li>')
            out.append('<li>%s' % md_inline(m.group(3), link_map))
            i += 1
            continue
        if not s:
            flush_para()
            # a blank line ends a list unless the next line continues it (indented)
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if lst and (j >= n or (len(lines[j]) - len(lines[j].lstrip(' '))) == 0
                        and not re.match(r'^([-*+]|\d+\.)\s', lines[j].strip())):
                close_lists()
            i += 1
            continue
        if lst and ind > lst[-1][0]:
            out.append(' ' + md_inline(s, link_map))
            i += 1
            continue
        if lst:
            close_lists()
        para.append(s)
        i += 1
    flush_para()
    close_lists()
    return '\n'.join(out)


# ----------------------------------------------------------------------------- crossplay guide import
class GuideImport(HTMLParser):
    KEEP = {'h2', 'h3', 'h4', 'p', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tr', 'td', 'th',
            'pre', 'code', 'b', 'i', 'em', 'strong', 'br', 'kbd'}
    SKIP_ALL = {'header', 'nav', 'script', 'style', 'button', 'title', 'head'}
    TABS = {'lin': 'Linux', 'win': 'Windows', 'man': 'Manual'}

    def __init__(self, ids, toc):
        super().__init__(convert_charrefs=True)
        self.ids, self.toc = ids, toc
        self.out = []
        self.stack = []       # closing strings
        self.skip = 0
        self.in_main = False
        self.heading = None
        self.idmap = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.skip:
            if tag not in ('br', 'meta', 'img', 'input', 'hr'):
                self.skip += 1
            return
        if tag == 'main':
            self.in_main = True
            return
        if not self.in_main:
            return
        cls = a.get('class', '')
        if tag in self.SKIP_ALL or (tag == 'div' and 'tabs' in cls.split()):
            self.skip = 1
            return
        if tag == 'div':
            c = cls.split()
            if 'tabbody' in c:
                self.out.append('<div class="tabbody"><div class="tablabel">%s</div>' % esc(self.TABS.get(a.get('data-t', ''), a.get('data-t', ''))))
                self.stack.append('</div>')
            elif 'note' in c:
                kind = 'bad' if 'bad' in c else 'warn' if 'warn' in c else 'info'
                self.out.append('<div class="callout c-%s">' % kind)
                self.stack.append('</div>')
            elif c and c[0] in ('cmd', 'lbl', 'card', 'cards'):
                self.out.append('<div class="g-%s">' % c[0])
                self.stack.append('</div>')
            else:
                self.stack.append('')
            return
        if tag == 'a':
            href = a.get('href', '')
            if href.startswith('#'):
                self.out.append('<a href="#guide-%s">' % attr(href[1:]))
                self.stack.append('</a>')
            elif href.startswith('http'):
                self.out.append('<a href="%s">' % attr(href))
                self.stack.append('</a>')
            else:
                self.stack.append('')
            return
        if tag in self.KEEP:
            extra = ''
            if tag in ('h2', 'h3', 'h4'):
                gid = a.get('id')
                hid = self.ids.make('guide-' + (gid or 'section'))
                if gid:
                    self.idmap[gid] = hid
                extra = ' id="%s"' % hid
                self.heading = [tag, hid, '']
            if tag in ('td', 'th') and a.get('colspan'):
                extra += ' colspan="%s"' % attr(a['colspan'])
            if tag == 'br':
                self.out.append('<br>')
                return
            if tag == 'table':
                self.out.append('<div class="tablewrap">')
            self.out.append('<%s%s>' % (tag, extra))
            self.stack.append('</%s>' % tag + ('</div>' if tag == 'table' else ''))
            return
        self.stack.append('')

    def handle_endtag(self, tag):
        if self.skip:
            self.skip -= 1
            return
        if tag == 'main':
            self.in_main = False
            return
        if not self.in_main or tag == 'br':
            return
        if self.stack:
            close = self.stack.pop()
            if self.heading and close.startswith('</h'):
                t, hid, title = self.heading
                if t == 'h2':
                    self.toc.append((2, hid, title.strip()))
                self.heading = None
                self.out.append(' <a class="hl" href="#%s">#</a>' % hid)
            self.out.append(close)

    def handle_data(self, data):
        if self.skip or not self.in_main:
            return
        if self.heading is not None:
            self.heading[2] += data
        self.out.append(esc(redact(data)))

    def result(self):
        s = ''.join(self.out)
        # anchors inside the guide point to the ids we assigned
        return re.sub(r'href="#guide-([^"]+)"', lambda m: 'href="#%s"' % self.idmap.get(m.group(1), 'guide-' + m.group(1)), s)


# ----------------------------------------------------------------------------- page shell
SITE = 'L4D2 360 / PGK documentation'
NAV = [
    ('index.html', 'Overview'),
    ('features.html', 'Features'),
    ('hud_vscripting.html', 'HUD scripting'),
    ('commands.html', 'Commands & cvars'),
    ('entities/index.html', 'Entities'),
    ('crossplay.html', 'Crossplay & PC'),
]
DEV_NAV = [
    ('dev/index.html', 'Dev overview'),
    ('dev/features_dev.html', 'Dev build'),
    ('dev/console_commands.html', 'All console commands'),
    ('dev/pc_features.html', 'PC port inventory'),
    ('dev/pc_install.html', 'PC dev packages'),
    ('dev/crossplay_technical.html', 'Crossplay internals'),
]

FILTER_JS = r"""
<script>
(function(){
  var box=document.getElementById('pagefilter'); if(!box) return;
  var rows=[].slice.call(document.querySelectorAll('tr.entry, table.md tbody tr, table.ref tbody tr'));
  box.addEventListener('input',function(){
    var q=box.value.toLowerCase().trim(), shown=0;
    rows.forEach(function(r){var hit=!q||r.textContent.toLowerCase().indexOf(q)>=0; r.style.display=hit?'':'none'; if(hit)shown++;});
    document.querySelectorAll('table.entries, table.md, table.ref').forEach(function(t){
      var any=[].some.call(t.tBodies[0].rows,function(r){return r.style.display!=='none';});
      var w=t.closest('.tablewrap')||t; w.style.display=(any||!q)?'':'none';});
    var c=document.getElementById('filtercount'); if(c) c.textContent=q?shown+' rows':'';
  });
})();
</script>"""


def page(rel, title, body, toc=(), active='', note='', root=''):
    if rel.startswith('dev/'):
        return dev_page(rel, title, body, toc, note)
    nav = ''.join('<a href="%s%s"%s>%s</a>' % (root, href, ' class="on"' if href == active else '', esc(lbl))
                  for href, lbl in NAV)
    toc_html = ''
    if toc:
        items = []
        for level, hid, t in toc:
            items.append('<a class="t%d" href="#%s">%s</a>' % (min(level, 3), hid, esc(redact(t))))
        toc_html = '<div class="toc">%s</div>' % ''.join(items)
    filt = ('<div class="filter"><input id="pagefilter" type="search" placeholder="Filter rows on this page" '
            'aria-label="Filter rows on this page"><span id="filtercount"></span></div>')
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s - %s</title><link rel="stylesheet" href="%sstyle.css"></head><body>'
            '<header class="top"><a class="brand" href="%sindex.html">%s</a><nav>%s</nav></header>'
            '<div class="layout"><aside class="side">%s%s</aside><main>%s<h1>%s</h1>%s</main></div>'
            '<footer>Generated %s by build_docs.py from the project sources - re-run it after editing them.</footer>'
            '%s<script src="%sdev/nav.js"></script></body></html>\n'
            % (esc(title), SITE, root, root, SITE, nav, filt, toc_html,
               ('<div class="banner">%s</div>' % note) if note else '', esc(title), body,
               time.strftime('%Y-%m-%d %H:%M'), FILTER_JS, root))


def dev_page(rel, title, body, toc=(), note=''):
    """A page of the dev/ folder: its own navigation and style.css, so the folder also works without the release pages."""
    nav = ''.join('<a href="%s"%s>%s</a>' % (h[4:], ' class="on"' if h == rel else '', esc(l)) for h, l in DEV_NAV)
    items = ''.join('<a class="t%d" href="#%s">%s</a>' % (min(lv, 3), hid, esc(redact(t))) for lv, hid, t in toc)
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>%s - %s (dev)</title><link rel="stylesheet" href="style.css"></head><body>'
            '<header class="top"><a class="brand" href="index.html">%s - DEV</a><nav>%s<a id="rel" href="../index.html">Release docs</a></nav></header>'
            '<div class="layout"><aside class="side"><div class="filter"><input id="pagefilter" type="search" '
            'placeholder="Filter rows on this page" aria-label="Filter rows on this page"><span id="filtercount"></span></div>%s</aside>'
            '<main>%s<h1>%s</h1>%s</main></div><footer>Generated %s by build_docs.py. Dev build only: do not ship this folder with the release.</footer>'
            '%s</body></html>\n'
            % (esc(title), SITE, SITE, nav, '<div class="toc">%s</div>' % items if items else '',
               '<div class="banner">%s</div>' % note if note else '', esc(title), body, time.strftime('%Y-%m-%d %H:%M'), FILTER_JS))


DEV_TEXT = re.compile(r'\bdev build\b|\bdev[- ]only\b|\(dev\)|pgk_(?:server|client|crossplay)_dev|dev package', re.I)


def split_dev_entries(nodes):
    """Entries of Features.txt that describe the dev build -> (release nodes, [dev entries])."""
    out, dev = [], []
    for nd in nodes:
        if nd[0] == 'entries':
            d = [e for e in nd[1] if DEV_TEXT.search(e.key + ' ' + e.text())]
            dev += d
            keep = [e for e in nd[1] if e not in d]
            if keep:
                out.append(('entries', keep))
        elif nd[0] == 'ul':
            keep = [x for x in nd[1] if not DEV_TEXT.search(' '.join(t for _, t in x[1]))]
            if keep:
                out.append(('ul', keep))
        else:
            out.append(nd)
    return out, dev


def release_md(text):
    """Markdown without the list items / paragraphs / table rows about the dev packages."""
    text = re.sub(r'(?ms)^## [\d.]*\s*Dev flavour.*?(?=^## |\Z)', '', text)
    text = text.replace('`<flavour>` is `release` or `dev` (see "Dev flavour").', '`<flavour>` is `release`.')
    out, skip = [], False
    for l in text.split('\n'):
        new = not l.strip() or re.match(r'\s*(?:[-*|#]|\d+[.)])', l)
        if new:
            skip = False
        if DEV_TEXT.search(l):
            if not re.match(r'\s*\|', l):
                skip = True
                while out and out[-1].strip() and not new and not re.match(r'\s*(?:[-*|#]|\d+[.)])', out[-1]):
                    out.pop()
            continue
        if not skip:
            out.append(l)
    return '\n'.join(out)


def write(rel, content):
    path = os.path.join(HERE, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
    return rel


# ----------------------------------------------------------------------------- entities
# Written from: Features.txt (sections 2, 5, 7, 9, 13 of the Xbox port), pc_port/server/feat_mapents.cpp,
# feat_walljump.cpp, feat_abilities.cpp, vscript_port/patches/weapons/weapons.c, and the Valve
# script_func_button lumps of The Last Stand. "quote" pulls the live Features.txt entry text by key.
ENTITIES = [
    {
        'name': 'weapon_custom_spawn',
        'kind': 'Point entity (new)',
        'platforms': [('xbox', 'Xbox 360 port'), ('pc', 'PC (pgk_server)')],
        'summary': 'A weapon_spawn that picks its weapon at random from up to 16 candidates. '
                   'A candidate that is a melee weapon turns the entity into a weapon_melee_spawn at the same place.',
        'quote': ['weapon_custom_spawn'],
        'base': 'weapon_spawn (CWeaponSpawnConfigurable) for a gun pick; weapon_melee_spawn for a melee pick',
        'keyvalues': [
            ('weapon_selection_1 ... weapon_selection_16', 'string', '(none)',
             'The candidates. One non-empty value is picked at random when the entity spawns. A gun name becomes the '
             'spawn\'s <code>weapon_selection</code>; a melee name (any <code>scripts/melee/&lt;name&gt;.txt</code>) '
             'makes a <code>weapon_melee_spawn</code> with <code>melee_weapon</code> = the pick. Xbox: up to 16 values, '
             'each up to 23 characters, passed to <code>weapon_selection</code> as written. PC: the <code>weapon_</code> '
             'prefix is optional (added for guns, removed for melees).'),
            ('origin', 'vector', '0 0 0', 'Position. Copied to the melee spawn.'),
            ('angles', 'angle', '0 0 0', 'Orientation. Copied to the melee spawn.'),
            ('spawnflags', 'flags', 'see Flags', 'Copied to the melee spawn. PC: when the entity has no spawnflags, 2 is used.'),
            ('spawn_without_director', 'boolean', '0', 'Xbox: copied to the melee spawn. A gun pick keeps it as a weapon_spawn key.'),
            ('(any other weapon_spawn keyvalue)', '-', '-', 'Gun pick: applies as on weapon_spawn (count, skin, ...). '
             'PC: every other key is kept on the resulting entity. Xbox: a melee pick copies only the keys above.'),
        ],
        'inputs': [('(inherited)', 'The inputs of weapon_spawn (gun pick) or weapon_melee_spawn (melee pick).')],
        'outputs': [('(inherited)', 'The outputs of weapon_spawn / weapon_melee_spawn.')],
        'flags': [('(inherited)', 'The spawnflags of weapon_spawn / weapon_melee_spawn (they are copied over).')],
        'notes': [
            'Xbox: the pick happens when the entity spawns (CWeaponSpawnConfigurable::Spawn); works for map entities, '
            'lump files, <code>ent_create</code> and scripts. Up to 32 weapon_custom_spawn entities per level are tracked; '
            'with no candidate set it stays a plain weapon_spawn.',
            'PC: the map entity lump is rewritten at level start (and on round restarts), so it covers entities in the map '
            'and stripper lumps; runtime <code>ent_create</code> is not covered. With no candidate set the entity is removed. '
            '<code>deload_guns 1</code> also removes it.',
        ],
        'example': '{\n"classname" "weapon_custom_spawn"\n"origin" "1 2 3"\n"weapon_selection_1" "weapon_rifle_ak47"\n'
                   '"weapon_selection_2" "katana"\n"weapon_selection_3" "weapon_smg"\n}\n\n'
                   '// VScript (Xbox: runtime spawning is supported)\n'
                   'SpawnEntityFromTable( "weapon_custom_spawn", { origin = self.GetOrigin(),\n'
                   '    weapon_selection_1 = "weapon_shotgun_chrome", weapon_selection_2 = "fireaxe" } )',
    },
    {
        'name': 'script_func_button',
        'kind': 'Point entity (The Last Stand)',
        'platforms': [('xbox', 'Xbox 360 port (added)'), ('pc', 'PC: native in the retail game')],
        'summary': 'A func_button without a brush: a point entity with an "extent" use box. The Last Stand\'s survival '
                   'lumps for c5m3_cemetery, c7m2_barge and c13m3_memorialbridge start their round with one. The 360 server '
                   'never had the class; the port spawns it as a real func_button with a +-extent use box at its origin '
                   '(no brush, nothing drawn, no physics body).',
        'quote': ['script_func_button entity'],
        'base': 'func_button',
        'keyvalues': [
            ('extent', 'vector', '-', 'Half-size of the use box around the origin (the box is origin +- extent). '
             'Example from c5m3_cemetery: <code>"12 18 7.5"</code>.'),
            ('origin', 'vector', '0 0 0', 'Centre of the use box.'),
            ('glow', 'target name', '-', 'As on func_button: the entity that glows for the button.'),
            ('(func_button keyvalues)', '-', '-', 'wait, speed, spawnflags, sounds, locked_sound, ... behave as on func_button.'),
        ],
        'inputs': [('Use', '+use or <code>ent_fire &lt;name&gt; use</code> presses it.'),
                   ('Lock / Unlock', 'As func_button.'),
                   ('(func_button inputs)', 'All other func_button inputs.')],
        'outputs': [('OnPressed', 'Fired when the button is used (the survival lumps send it to the director: PanicEvent).'),
                    ('(func_button outputs)', 'All other func_button outputs.')],
        'flags': [('1024', 'Use activates (func_button flag; the TLS lumps set it).'),
                  ('(func_button flags)', 'All func_button spawnflags.')],
        'notes': ['Features.txt: "+use, "ent_fire &lt;name&gt; use", OnPressed, glow and lock all behave as on PC. '
                  'Works for any map or lump that places one."'],
        'example': '{\n"classname" "script_func_button"\n"targetname" "survival_button"\n"origin" "8983 -6574.39 242.5"\n'
                   '"extent" "12 18 7.5"\n"spawnflags" "1024"\n"wait" "3"\n"glow" "prop_survival_radio"\n'
                   '"OnPressed" "director,PanicEvent,,0,-1"\n}',
    },
    {
        'name': 'weapon_smg_mp5_spawn',
        'aliases': ['weapon_rifle_sg552_spawn', 'weapon_sniper_awp_spawn', 'weapon_sniper_scout_spawn'],
        'kind': 'Point entity (Counter-Strike guns)',
        'platforms': [('xbox', 'Xbox 360 port (added)'), ('pc', 'PC: native in the retail game')],
        'summary': 'Spawns for the CS guns. The 360 server had no weapon_smg_mp5_spawn / weapon_rifle_sg552_spawn / '
                   'weapon_sniper_awp_spawn / weapon_sniper_scout_spawn classes, so maps, lump files and scripts that '
                   'placed them got nothing. They are now made as a weapon_spawn with weapon_selection set to the gun and '
                   'spawn_without_director 1, so each places its gun itself like the other spawn classes (the map\'s '
                   'classname key keeps the CS name).',
        'quote': ['CS guns + M60'],
        'base': 'weapon_spawn',
        'keyvalues': [
            ('weapon_selection', 'string', 'weapon_smg_mp5 / weapon_rifle_sg552 / weapon_sniper_awp / weapon_sniper_scout',
             'Set from the classname.'),
            ('spawn_without_director', 'boolean', '1', 'Set automatically: the spawn places its gun without the director.'),
            ('(weapon_spawn keyvalues)', '-', '-', 'count, skin, weaponskin, spawnflags, ... as on weapon_spawn.'),
        ],
        'inputs': [('(weapon_spawn inputs)', 'As weapon_spawn.')],
        'outputs': [('(weapon_spawn outputs)', 'As weapon_spawn.')],
        'flags': [('(weapon_spawn flags)', 'As weapon_spawn.')],
        'notes': ['The gun is precached when the spawn picks it (on-demand gun precache).'],
        'example': '{\n"classname" "weapon_sniper_awp_spawn"\n"origin" "0 0 0"\n"count" "1"\n}',
    },
    {
        'name': 'ability_*',
        'slug': 'ability',
        'kind': 'Infected ability entities (stock classes, new input + keyvalues)',
        'platforms': [('xbox', 'Xbox 360 port'), ('pc', 'PC (pgk_server)')],
        'summary': 'The special-infected ability entities (ability_lunge, ability_charge, ability_spit, ability_vomit, '
                   'ability_tongue, ability_throw, ability_leap ...) can be created and taken over by any player, '
                   'survivors included.',
        'quote': ['ent_fire ability_* takecontrol', 'claw_must_be_equipped 1'],
        'base': 'CBaseAbility',
        'keyvalues': [
            ('claw_must_be_equipped', 'boolean', '0', 'The ability only activates while a claw (any claw) is the owner\'s '
             'active weapon. Also on a WEAPON (2026-12-14): once the owner holds a weapon with it, the owner\'s ability '
             'gets it too (it stays on).'),
            ('allow_walljump / can_walljump', 'boolean', '0', 'PC (2026-12-14): on the ability_lunge itself (or on a weapon '
             'its owner carries) that lunge can wall-kick off every solid non-trigger entity. On other entities see '
             '<a href="any_entity.html#kv-allow-walljump">allow_walljump</a>.'),
        ],
        'inputs': [('takecontrol', 'The activator gets this ability (owner + parented to them); any other ability taken '
                    'this way is deleted. Nothing happens when another player is using it. Survivors too (the Tank throw '
                    'works on survivors).')],
        'outputs': [('(stock)', 'No new outputs. Scripts see the GSC event <code>ability_use( ability, abilityEntity )</code>.')],
        'flags': [],
        'notes': ['The ability follows the character on idle / take-over (a bot takes it with the survivor and hands it back).'],
        'example': 'ent_create ability_lunge; wait 4; ent_fire ability_lunge takecontrol\n\n'
                   'weapon = SpawnEntityFromTable( "weapon_hunter_claw", { origin = self.GetOrigin(),\n'
                   '  claw_must_be_equipped = 1, allow_infected = 1 } )\n'
                   'ability = SpawnEntityFromTable( "ability_lunge", { origin = self.GetOrigin() } )\n'
                   'DoEntFire( "!self", "takecontrol", "", 0, self, ability )\n'
                   'DoEntFire( "!self", "use", "", 0, self, weapon )   // -> lunge only with the claw out',
    },
    {
        'name': 'Any entity: PGK keyvalues and inputs',
        'slug': 'any_entity',
        'kind': 'Keyvalues / inputs added to every entity (or every entity of a group)',
        'platforms': [('xbox', 'Xbox 360 port'), ('pc', 'PC (pgk_server)')],
        'summary': 'Keyvalues and inputs the port adds to existing entity classes. They can be set as map keyvalues, '
                   'with ent_create, SpawnEntityFromTable or AddOutput (an unquoted AddOutput value is the rest of the line).',
        'quote': ['allow_infected 1', 'allow_walljump 1', 'Effects 1024', 'ent_fire <n> modelscale',
                  'ent_fire <n> alpha 0-255', 'Weapon skins (view model)', 'Weapon spawn skins'],
        'base': 'CBaseEntity and subclasses',
        'keyvalues': [
            ('allow_infected', 'boolean', '0', 'The infected team can +use that entity (buttons, func_brush, weapon_*, '
             'weapon_*_spawn, prop_minigun / prop_minigun_l4d1, anything usable).'),
            ('allow_walljump', 'boolean', '0', 'Also <code>can_walljump</code>. A lunging hunter can wall-kick off that entity '
             'like off a map wall: props (any solid type), func_brush, env_physics_blocker, anything spawned or dynamic '
             '(stock: only the world). 0 turns it off. Server-only: works for unpatched players too.'),
            ('claw_must_be_equipped', 'boolean', '0', 'On an ability or a weapon: see <a href="ability.html">ability_*</a>.'),
            ('effects', 'flags', '0', 'Bit 1024: a prop is invisible to the player it is parented to (everyone else sees it). '
             'Who sees it is set by <code>ef_hidefromparent</code> (0 never, 1 only in a third-person view (default), 2 always).'),
            ('skin', 'integer', '0', 'On weapons and weapon spawns: also changes the first-person view model.'),
            ('weaponskin', 'integer', '-', 'The Last Stand\'s weapon spawn skin key: a weapon taken from the spawn keeps it.'),
        ],
        'inputs': [
            ('modelscale', 'Players, infected, props and weapons scale whole (stock 360 only stretched the pelvis). '
             'PC: a new modelscale input on CBaseAnimating.'),
            ('alpha 0-255', 'Fades anything, carried guns and items included (in hand, holstered, and first-person).'),
            ('skin N', 'On a weapon: also the view model.'),
            ('takecontrol', 'On an ability_* entity: see <a href="ability.html">ability_*</a>.'),
            ('runscriptcode', 'The rest of the command line is the code, \';\' included; self / activator / caller are '
             'the usual ones and GSC calls work.'),
            ('addoutput', 'Unquoted: the value is the rest of the line (<code>ent_fire prop_dynamic addoutput can_walljump 1</code>).'),
        ],
        'outputs': [],
        'flags': [],
        'notes': ['Targets: <code>@name@</code> is a player by name; <code>!picker</code> is the issuer\'s aim; '
                  'several <code>*</code> wildcards work in names and classnames.'],
        'example': 'ent_fire func_button addoutput "allow_infected 1"\n'
                   'ent_fire prop_dynamic addoutput can_walljump 1\n'
                   'SpawnEntityFromTable( "prop_dynamic", { model = "models/props_junk/gnome.mdl", origin = self.GetOrigin(),\n'
                   '    allow_walljump = 1, effects = 1024 } )\n'
                   'ent_fire !picker modelscale 2\n'
                   'ent_fire !picker alpha 128',
    },
    {
        'name': 'weapon_<manifest name>',
        'slug': 'weapon_manifest',
        'kind': 'New weapon classes from scripts/weapons/weapon_manifest.txt',
        'platforms': [('xbox', 'Xbox 360 port')],
        'summary': 'New weapons (up to 128) listed in scripts/weapons/weapon_manifest.txt with a script '
                   'scripts/weapons/&lt;name&gt;.txt become their own weapon classes ("give &lt;name&gt;"), built on a stock '
                   'gun ("WeaponBase"), with their own models, sounds, HUD icon, clip and ammo.',
        'quote': ['Weapon manifest', 'Custom weapon-script keys'],
        'base': 'the stock gun named by "WeaponBase" (or picked by "WeaponType")',
        'keyvalues_title': 'Weapon-script keys (in the weapon script file, not entity keyvalues)',
        'keyvalues': 'WEAPON_SCRIPT_KEYS',
        'inputs': [('(base gun inputs)', 'As the stock weapon it is built on.')],
        'outputs': [],
        'flags': [],
        'notes': ['PC: the manifest is listed as "needs port" in the PC port inventory; the custom weapon-script keys are '
                  'ported.', 'Reload the scripts with <code>reload_weapons</code>.'],
        'example': '// scripts/weapons/weapon_manifest.txt lists weapon_mygun; scripts/weapons/weapon_mygun.txt:\n'
                   'WeaponData\n{\n    "WeaponBase"   "weapon_pumpshotgun"\n    "Bullets"      "12"\n'
                   '    "FullAuto"     "1"\n    "max_ammo"     "96"\n    ...\n}\n\ngive mygun',
    },
]


def find_entries(nodes, key):
    """Entries in parsed nodes whose key starts with / equals key (case-insensitive)."""
    k = key.lower()
    hits = []
    for node in nodes:
        if node[0] == 'entries':
            for e in node[1]:
                if any(kk.lower().startswith(k) for kk in e.keys) or e.key.lower().startswith(k):
                    hits.append(e)
    return hits


def weapon_key_rows(nodes):
    rows = []
    in_sec = False
    for node in nodes:
        if node[0] == 'h':
            in_sec = node[2].lower().startswith('weapon-script keyvalues')
            continue
        if in_sec and node[0] == 'entries':
            for e in node[1]:
                m = re.match(r'^"([^"]+)"\s+(.*)$', e.key)
                name, example = (m.group(1), m.group(2)) if m else (e.key, '')
                rows.append((name, 'string' if example.startswith('"') else 'number', example,
                             join_fragments(e.frags)))
    return rows


def build_entities(feat_nodes, index):
    pages = []
    for ent in ENTITIES:
        slug = ent.get('slug', ent['name'])
        rel = 'entities/%s.html' % slug
        ids = Ids()
        toc = []
        body = []
        body.append('<div class="entmeta">%s<span class="kind">%s</span></div>' %
                    (''.join('<span class="badge b-%s">%s</span>' % (c, esc(l)) for c, l in ent['platforms']),
                     esc(ent['kind'])))
        if ent.get('aliases'):
            body.append('<p>Also: %s</p>' % ', '.join('<code>%s</code>' % esc(a) for a in ent['aliases']))
        body.append('<p class="lead">%s</p>' % ent['summary'])
        body.append('<p><b>Based on:</b> %s</p>' % esc(ent['base']))
        # keyvalues
        kv = ent['keyvalues']
        hid = ids.make('keyvalues')
        toc.append((2, hid, 'Keyvalues'))
        body.append('<h2 id="%s">%s <a class="hl" href="#%s">#</a></h2>' % (hid, esc(ent.get('keyvalues_title', 'Keyvalues')), hid))
        if kv == 'WEAPON_SCRIPT_KEYS':
            rows = weapon_key_rows(feat_nodes)
            body.append('<div class="tablewrap"><table class="ref"><thead><tr><th>Key</th><th>Type</th><th>Example</th>'
                        '<th>Description</th></tr></thead><tbody>')
            for name, typ, example, desc in rows:
                rid = ids.make('kv-' + name)
                body.append('<tr id="%s"><td><code>%s</code></td><td>%s</td><td><code>%s</code></td><td>%s</td></tr>'
                            % (rid, esc(name), typ, esc(example), desc))
            body.append('</tbody></table></div>')
        else:
            body.append('<div class="tablewrap"><table class="ref"><thead><tr><th>Name</th><th>Type</th><th>Default</th>'
                        '<th>Description</th></tr></thead><tbody>')
            for name, typ, default, desc in kv:
                rid = ids.make('kv-' + name.split(' ')[0])
                body.append('<tr id="%s"><td><code>%s</code></td><td>%s</td><td>%s</td><td>%s</td></tr>'
                            % (rid, esc(name), esc(typ), esc(default), desc))
            body.append('</tbody></table></div>')
        for title, key in (('Inputs', 'inputs'), ('Outputs', 'outputs'), ('Flags', 'flags')):
            hid = ids.make(key)
            toc.append((2, hid, title))
            body.append('<h2 id="%s">%s <a class="hl" href="#%s">#</a></h2>' % (hid, title, hid))
            if ent[key]:
                body.append('<div class="tablewrap"><table class="ref"><thead><tr><th>%s</th><th>Description</th></tr></thead><tbody>'
                            % ('Value' if key == 'flags' else 'Name'))
                for name, desc in ent[key]:
                    body.append('<tr><td><code>%s</code></td><td>%s</td></tr>' % (esc(name), desc))
                body.append('</tbody></table></div>')
            else:
                body.append('<p class="muted">None added.</p>')
        if ent['notes']:
            hid = ids.make('notes')
            toc.append((2, hid, 'Notes'))
            body.append('<h2 id="%s">Notes <a class="hl" href="#%s">#</a></h2><ul>%s</ul>' %
                        (hid, hid, ''.join('<li>%s</li>' % n for n in ent['notes'])))
        hid = ids.make('example')
        toc.append((2, hid, 'Example usage'))
        body.append('<h2 id="%s">Example usage <a class="hl" href="#%s">#</a></h2><pre class="code">%s</pre>'
                    % (hid, hid, esc(ent['example'])))
        # live source text
        quotes = []
        for q in ent['quote']:
            for e in find_entries(feat_nodes, q):
                if e.anchor and e not in quotes:
                    quotes.append(e)
        hid = ids.make('source')
        toc.append((2, hid, 'Source text'))
        body.append('<h2 id="%s">Source text (Features.txt) <a class="hl" href="#%s">#</a></h2>' % (hid, hid))
        if quotes:
            for e in quotes:
                body.append('<blockquote><p><a href="../features.html#%s"><code>%s</code></a></p><p>%s</p></blockquote>'
                            % (e.anchor, esc(e.key), join_fragments([(i, redact(t)) for i, t in e.frags])))
        else:
            body.append('<p class="muted">No matching Features.txt entry found (the source text may have changed).</p>')
            warn('entity %s: no Features.txt entry for %s' % (ent['name'], ent['quote']))
        pages.append((rel, ent, ''.join(body), toc))
        index.append({'t': ent['name'], 'u': rel, 'x': re.sub(r'<[^>]+>', '', ent['summary'])[:180]})
    for rel, ent, body, toc in pages:
        write(rel, page(rel, ent['name'], body, toc, active='entities/index.html', root='../'))
    # index
    rows = ''.join('<tr><td><a href="%s.html"><code>%s</code></a></td><td>%s</td><td>%s</td><td>%s</td></tr>'
                   % (attr(ent.get('slug', ent['name'])), esc(ent['name']), esc(ent['kind']),
                      ''.join('<span class="badge b-%s">%s</span> ' % (c, esc(l)) for c, l in ent['platforms']),
                      ent['summary'][:220] + ('...' if len(ent['summary']) > 220 else ''))
                   for ent in ENTITIES)
    body = ('<p>Entities and entity keyvalues added or changed by the port, in Valve Developer Wiki style. '
            'Each page lists keyvalues, inputs, outputs, flags and an example, and quotes the live Features.txt text.</p>'
            '<div class="tablewrap"><table class="ref"><thead><tr><th>Entity</th><th>Kind</th><th>Platforms</th>'
            '<th>Summary</th></tr></thead><tbody>%s</tbody></table></div>' % rows)
    write('entities/index.html', page('entities/index.html', 'Custom entities', body, active='entities/index.html', root='../'))
    return [p[0] for p in pages] + ['entities/index.html']


# ----------------------------------------------------------------------------- pages
DEV_MOVED = []


def build_txt_page(srckey, rel, title, note, index, cvar_sections=(), extra_top=''):
    text = read(SRC[srckey])
    if text is None:
        write(rel, page(rel, title, '<p class="muted">Source file missing.</p>', active=rel))
        return None
    if srckey == 'features':      # the generated list is a dev page
        text = text.replace('(full list: console_commands.html, "Removed commands and cvars"; ', '(')
    nodes = parse_txt(text, cvar_sections=cvar_sections)
    if srckey == 'features':
        nodes, moved = split_dev_entries(nodes)
        DEV_MOVED.extend(moved)
    if srckey == 'dev' and DEV_MOVED:
        nodes = nodes + [('h', 1, 'From the feature list', '', 0), ('entries', DEV_MOVED)]
    ids = Ids()
    toc = []
    body, first = render_nodes(nodes, ids, rel, toc, index)
    sub = '<p class="srcline">Source: <code>%s</code> (%d lines)%s</p>' % (
        esc(os.path.relpath(SRC[srckey], ROOT)), text.count('\n') + 1,
        (' - original title: <i>%s</i>' % esc(first)) if first else '')
    write(rel, page(rel, title, sub + extra_top + body, toc, active=rel, note=note))
    return nodes


def entries_in(nodes, section_pred):
    """Yield (section title, subsection title, Entry) for sections matching section_pred."""
    sec, sub = '', ''
    for node in nodes:
        if node[0] == 'h':
            if node[1] == 1:
                sec, sub = node[2], ''
            else:
                sub = node[2]
            continue
        if node[0] == 'entries' and section_pred(sec):
            for e in node[1]:
                yield sec, sub, e


def build_commands(feat_nodes, index):
    rel = 'commands.html'
    ids = Ids()
    toc = []
    body = ['<p>Reference tables generated from the console-command, client-menu, cvar and network sections of '
            '<a href="features.html">Features.txt</a> (Xbox 360 port). Each name links to its full entry.</p>']

    def table(title, rows, with_default=False, page_='features.html'):
        hid = ids.make(title)
        toc.append((2, hid, title))
        body.append('<h2 id="%s">%s <a class="hl" href="#%s">#</a></h2>' % (hid, esc(title), hid))
        body.append('<div class="tablewrap"><table class="ref"><thead><tr><th>Name</th>%s<th>Description</th><th>Section</th>'
                    '</tr></thead><tbody>' % ('<th>Default</th>' if with_default else ''))
        for sec, sub, e in rows:
            bs = badges(e.key + ' ' + e.text())
            body.append('<tr><td>%s</td>%s<td>%s%s</td><td class="muted">%s</td></tr>' % (
                '<br>'.join('<a href="%s#%s"><code>%s</code></a>' % (page_, e.anchor, esc(k)) for k in e.keys if k),
                ('<td>%s</td>' % (('<code>%s</code>' % esc(e.default)) if e.default else '')) if with_default else '',
                badge_html(bs) + (' ' if bs else ''), join_fragments([(i, redact(t)) for i, t in e.frags]),
                esc(sec + (' / ' + sub if sub else ''))))
        body.append('</tbody></table></div>')

    def sec_is(*words):
        return lambda s: any(w in s.upper() for w in words)

    if feat_nodes:
        table('Console commands', list(entries_in(feat_nodes, sec_is('CONSOLE COMMANDS'))))
        table('Console variables and commands added or changed', list(entries_in(feat_nodes, sec_is('CONSOLE VARIABLES'))),
              with_default=True)
        menu = [r for r in entries_in(feat_nodes, sec_is('CLIENT MENUS'))
                if re.match(r'^[a-z+"<]', r[2].key)]
        table('Client menu commands, cvars and keys', menu)
        table('Players, network and weapons commands', [
            r for r in entries_in(feat_nodes, sec_is('PLAYERS', 'NETWORK', 'WEAPONS'))
            if re.match(r'^(?:[a-z_]+\s|[a-z_]+$|give\b|sv_|rate\b)', r[2].key) and not r[2].key.startswith('weapon_custom')])
    write(rel, page(rel, 'Commands & cvars', ''.join(body), toc, active=rel))


def build_crossplay(index):
    rel = 'crossplay.html'
    ids = Ids()
    toc = []
    body = ['<p>How Xbox 360 and PC Left 4 Dead 2 play together, and how to install the PC plugins. '
            'Everything here needs the PC plugins (PC side) and/or the crossplay engine (Xbox side).</p>']
    link_map = {'CROSSPLAY.md': '#cp-guide', 'INSTALL.md': '#cp-install', 'FEATURES_PC.md': '#cp-install'}
    guide = read(SRC['guide'])
    if guide is not None:
        hid = ids.make('cp-guide')
        toc.append((1, hid, 'Player guide'))
        body.append('<h2 id="%s">Player guide <span class="hsub">crossplay_guide.html (kit)</span> '
                    '<a class="hl" href="#%s">#</a></h2>' % (hid, hid))
        gtoc = []
        gi = GuideImport(ids, gtoc)
        gi.feed(guide)
        gi.close()
        body.append('<div class="guide">%s</div>' % demote(gi.result()))
        toc.extend((2, h, t) for _, h, t in gtoc)
        index.append({'t': 'Crossplay player guide', 'u': rel + '#' + hid, 'x': 'Xbox joins PC, PC joins Xbox'})
    inst = read(SRC['install'])
    if inst is not None:
        toc.append((1, 'cp-install', 'Installing the PC plugins'))
        body.append('<h2 id="cp-install">Installing the PC plugins <span class="hsub">pc_port/INSTALL.md</span> '
                    '<a class="hl" href="#cp-install">#</a></h2>')
        sub = []
        body.append(md_to_html(release_md(inst), ids, rel, sub, index, h_offset=1, toc_max=2, link_map=link_map, id_prefix='inst-'))
        toc.extend((2, h, t) for lv, h, t in sub if lv == 2)
    win = None      # the friend package holds dev builds: dev/pc_install.html
    readmes = sorted(p for p in glob.glob(RELEASE_READMES) if '-dev' not in p)
    if win is not None or readmes:
        toc.append((1, 'cp-readmes', 'Package READMEs'))
        body.append('<h2 id="cp-readmes">Package READMEs <a class="hl" href="#cp-readmes">#</a></h2>')
        if win is not None:
            body.append('<h3 id="cp-readme-windows">Windows package (windows ship/README.txt) '
                        '<a class="hl" href="#cp-readme-windows">#</a></h3><pre class="code">%s</pre>' % esc(redact(win)))
            toc.append((2, 'cp-readme-windows', 'Windows package'))
        groups = {}
        for p in readmes:
            t = read(p)
            if t is None:
                continue
            groups.setdefault(t, []).append(os.path.basename(os.path.dirname(p)))
        for t, pk in groups.items():
            hid = ids.make('cp-readme-' + pk[0])
            body.append('<h3 id="%s">%s <a class="hl" href="#%s">#</a></h3><pre class="code">%s</pre>'
                        % (hid, esc(', '.join(pk)), hid, esc(redact(t))))
    write(rel, page(rel, 'Crossplay & PC install', '\n'.join(body), toc, active=rel,
                    note='<span class="badge b-pc">PC</span> <span class="badge b-xbox">Xbox</span> '
                         'Crossplay needs the PGK PC plugins and the crossplay Xbox engine.'))


def demote(s):
    """Guide headings h2/h3/h4 -> h3/h4/h5 (the guide sits under an h2)."""
    for a, b in (('h4', 'h5'), ('h3', 'h4'), ('h2', 'h3')):
        s = s.replace('<%s' % a, '<%s' % b).replace('</%s>' % a, '</%s>' % b)
    return s


def build_pc_features(index):
    rel = 'dev/pc_features.html'
    text = read(SRC['pcfeat'])
    if text is None:
        write(rel, page(rel, 'PC port inventory', '<p class="muted">Source file missing.</p>', active=rel))
        return
    ids = Ids()
    toc = []
    body = md_to_html(text, ids, rel, toc, index, h_offset=1, toc_max=2,
                      link_map={'CROSSPLAY.md': 'crossplay_technical.html', 'INSTALL.md': 'pc_install.html'})
    toc = [(lv - 1 if lv > 1 else 1, h, t) for lv, h, t in toc if lv >= 2]
    write(rel, page(rel, 'PC port inventory', '<p class="srcline">Source: <code>pc_port/FEATURES_PC.md</code></p>' + body,
                    toc, active=rel,
                    note='<span class="badge b-pc">PC only</span> Which Xbox features exist on PC L4D2 (2.2.4.3), '
                         'in which plugin, and their porting status. Status entries are as written in the source.'))


def build_dev_install(index):
    rel, ids, toc, body = 'dev/pc_install.html', Ids(), [], []
    inst = read(SRC['install'])
    if inst is not None:
        body.append(md_to_html(inst, ids, rel, toc, index, h_offset=1, toc_max=2,
                               link_map={'CROSSPLAY.md': 'crossplay_technical.html', 'FEATURES_PC.md': 'pc_features.html'}))
    packs = [('Windows package', read(SRC['winreadme']))] + [(os.path.basename(os.path.dirname(p)), read(p))
                                                             for p in sorted(glob.glob(RELEASE_READMES)) if '-dev' in p]
    for t, txt in packs:
        if txt is not None:
            hid = ids.make('pkg-' + t)
            toc.append((2, hid, t))
            body.append('<h2 id="%s">%s</h2><pre class="code">%s</pre>' % (hid, esc(t), esc(redact(txt))))
    write(rel, page(rel, 'PC dev packages', ''.join(body), toc))


def build_dev_crossplay(index):
    rel, toc = 'dev/crossplay_technical.html', []
    how = read(SRC['crossplay'])
    body = md_to_html(how, Ids(), rel, toc, index, h_offset=1, toc_max=2,
                      link_map={'INSTALL.md': 'pc_install.html', 'FEATURES_PC.md': 'pc_features.html'}) if how else ''
    write(rel, page(rel, 'Crossplay: how it works', body, toc))


def build_dev_index(dev_index):
    cards = [('features_dev.html', 'Dev build features', 'PGK natives, command filter, web panel, alias commands, crash protections, debug tools.'),
             ('console_commands.html', 'Every console command', 'Every command and cvar of the game with its flags (generated list).'),
             ('pc_features.html', 'PC port inventory', 'Which features exist on PC and how far each one is.'),
             ('pc_install.html', 'PC dev packages', 'Installing the dev plugins.'),
             ('crossplay_technical.html', 'Crossplay internals', 'How the two games talk, what is patched, test steps.')]
    idx = [dict(d, u=d['u'][4:]) for d in dev_index]
    body = ('<p class="lead">The dev build has every release feature plus the ones here. This folder is separate: leave it out of a '
            'release and the release docs keep working, with no link to it.</p><div class="search"><input id="q" type="search" '
            'placeholder="Search the dev pages" aria-label="Search"><div id="results"></div></div><div class="cards">%s</div>'
            '<script>var IDX=%s;</script>%s' % (
                ''.join('<a class="card" href="%s"><b>%s</b><span>%s</span></a>' % (h, esc(t), esc(d)) for h, t, d in cards),
                json.dumps(idx, separators=(',', ':')).replace('</', '<\\/'), SEARCH_JS))
    write('dev/index.html', page('dev/index.html', 'Dev documentation', body))
    # loaded by every release page; a missing file does nothing
    write('dev/nav.js', "(function(){var s=document.currentScript,n=document.querySelector('header.top nav');if(!s||!n)return;"
                        "var a=document.createElement('a');a.href=s.getAttribute('src').replace('nav.js','index.html');"
                        "a.textContent='Dev build';n.appendChild(a);})();\n")
    shutil.copyfile(os.path.join(HERE, 'style.css'), os.path.join(HERE, 'dev', 'style.css'))


def build_index(index, built):
    rel = 'index.html'
    cards = [
        ('features.html', 'Features', 'Everything the Xbox 360 port adds or fixes (Features.txt): players, HUD, lobby, '
         'client menus, console commands, cvars, scripting, GSC events, weapons, memory, converter, performance, network.'),
        ('hud_vscripting.html', 'HUD scripting', 'Every HUD element as a script object (HUD_vscripting.txt).'),
        ('commands.html', 'Commands & cvars', 'Reference tables of the console commands and cvars, with defaults.'),
        ('entities/index.html', 'Custom entities', 'weapon_custom_spawn, script_func_button, CS gun spawns, ability_*, '
         'entity keyvalues, manifest weapons.'),
        ('crossplay.html', 'Crossplay & PC install', 'Xbox 360 <-> PC crossplay guide and PC plugin install.'),
    ]
    body = ('<p class="lead">Documentation of the Left 4 Dead 2 Xbox 360 port (patched game DLLs, PGK features, '
            'Squirrel 3 VScript) and the PC port / crossplay plugins.</p>'
            '<div class="search"><input id="q" type="search" placeholder="Search every page (commands, cvars, features, entities ...)" '
            'aria-label="Search"><div id="results"></div></div>'
            '<h2 id="pages">Pages <a class="hl" href="#pages">#</a></h2><div class="cards">%s</div>'
            '<h2 id="legend">Badges <a class="hl" href="#legend">#</a></h2><p>%s</p>'
            '<script>var IDX=%s;</script>%s'
            % (''.join('<a class="card" href="%s"><b>%s</b><span>%s</span></a>' % (h, esc(t), esc(d)) for h, t, d in cards),
               ' '.join(badge_html([(c, l)]) + ' ' + d for c, l, d in [
                   ('xbox', 'Xbox only', 'Xbox 360 only'), ('pc', 'PC only', 'PC only'),
                   ('cheat', 'cheat', 'needs sv_cheats'), ('patched', 'patched players only', 'only players with the patch see it'),
                   ('fix', 'stock bug fix', 'fixes a bug of the original game'), ('exp', 'experimental', 'experimental / not deployed'),
                   ('date', '2026-12-13', 'date the feature was added')]),
               json.dumps(index, separators=(',', ':')).replace('</', '<\\/'), SEARCH_JS))
    write(rel, page(rel, 'Overview', body, active=rel))


SEARCH_JS = r"""
<script>
(function(){
  var q=document.getElementById('q'), res=document.getElementById('results');
  function e(s){return s.replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
  q.addEventListener('input',function(){
    var t=q.value.toLowerCase().trim(); if(t.length<2){res.innerHTML='';return;}
    var words=t.split(/\s+/), out=[];
    for(var i=0;i<IDX.length&&out.length<80;i++){var d=IDX[i], h=(d.t+' '+(d.x||'')+' '+(d.s||'')).toLowerCase();
      if(words.every(function(w){return h.indexOf(w)>=0;})) out.push(d);}
    res.innerHTML=out.length?out.map(function(d){return '<a href="'+e(d.u)+'"><b>'+e(d.t)+'</b><span>'+e(d.u.split('#')[0])+(d.s?' - '+e(d.s):'')+'</span><i>'+e(d.x||'')+'</i></a>';}).join(''):'<p class="muted">No match.</p>';
  });
})();
</script>"""


# ----------------------------------------------------------------------------- verification
class Checker(HTMLParser):
    VOID = {'br', 'meta', 'link', 'input', 'hr', 'img', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.errors, self.ids, self.hrefs = [], [], set(), []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if 'id' in a:
            if a['id'] in self.ids:
                self.errors.append('duplicate id %s' % a['id'])
            self.ids.add(a['id'])
        for k in ('href', 'src'):
            if a.get(k):
                self.hrefs.append(a[k])
        if tag not in self.VOID:
            self.stack.append((tag, self.getpos()))

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack:
            self.errors.append('stray </%s> at %s' % (tag, self.getpos()))
            return
        if self.stack[-1][0] == tag:
            self.stack.pop()
            return
        names = [t for t, _ in self.stack]
        if tag in names:
            while self.stack and self.stack[-1][0] != tag:
                t, pos = self.stack.pop()
                if t not in ('p', 'li', 'td', 'th', 'tr'):
                    self.errors.append('unclosed <%s> from %s' % (t, pos))
            self.stack.pop()
        else:
            self.errors.append('stray </%s> at %s' % (tag, self.getpos()))


def verify(files):
    ok = True
    parsed = {}
    for rel in files:
        with open(os.path.join(HERE, rel), encoding='utf-8') as f:
            c = Checker()
            c.feed(f.read())
            c.close()
        leftover = [t for t, _ in c.stack if t not in ('p', 'li')]
        if leftover:
            c.errors.append('unclosed at end: %s' % leftover)
        parsed[rel] = c
        for e in c.errors[:10]:
            print('HTML %s: %s' % (rel, e))
            ok = False
    bad = 0
    for rel, c in parsed.items():
        base = os.path.dirname(rel)
        for h in c.hrefs:
            if h.startswith(('http://', 'https://', 'mailto:')):
                continue
            path, _, frag = h.partition('#')
            target = os.path.normpath(os.path.join(base, path)) if path else rel
            if not os.path.exists(os.path.join(HERE, target)):
                print('LINK %s -> %s: file missing' % (rel, h))
                bad += 1
                continue
            if frag and target in parsed and frag not in parsed[target].ids:
                print('LINK %s -> %s: anchor missing' % (rel, h))
                bad += 1
    if bad:
        ok = False
    print('verify: %d pages, %d links checked, %s' % (len(files), sum(len(c.hrefs) for c in parsed.values()),
                                                      'OK' if ok else 'PROBLEMS'))
    return ok


def verify_split(files):
    """Release pages must not link to dev/ (other than the optional nav.js) nor mention dev-only things."""
    ok = True
    for rel in files:
        if rel.startswith('dev/'):
            continue
        t = open(os.path.join(HERE, rel), encoding='utf-8').read()
        t = re.sub(r'<script src="(?:\.\./)*dev/nav\.js"></script>', '', t)
        hits = re.findall(r'href="[^"]*dev/[^"]*"|features_dev|pc_features|console_commands\.html', t) + [m.group(0) for m in DEV_TEXT.finditer(t)]
        if hits:
            print('SPLIT %s: dev content left: %s' % (rel, sorted(set(hits))[:8]))
            ok = False
    print('split: release pages are', 'clean' if ok else 'NOT clean')
    return ok


# ----------------------------------------------------------------------------- main
def main():
    index = []
    dev_index = []
    built = []
    for old in ('features_dev.html', 'pc_features.html', 'console_commands.html'):   # now in dev/
        if os.path.exists(os.path.join(HERE, old)):
            os.remove(os.path.join(HERE, old))
    os.makedirs(os.path.join(HERE, 'dev'), exist_ok=True)
    feat_nodes = build_txt_page(
        'features', 'features.html', 'Features (Xbox 360 port)',
        '<span class="badge b-xbox">Xbox 360</span> The features of the Xbox 360 port.',
        index, cvar_sections=('VARIABLES',))
    built.append('features.html')
    dev_nodes = build_txt_page(
        'dev', 'dev/features_dev.html', 'Dev build features',
        '<span class="badge b-dev">dev build only</span> Everything on this page is in the <b>dev build only</b> '
        '(the debug modpack), not in the release. The dev build also has every release feature from '
        'the release docs, except the pcmd_ / scmd_ prefixes.', dev_index)
    built.append('dev/features_dev.html')
    build_txt_page('hud', 'hud_vscripting.html', 'HUD scripting',
                   'Every HUD the game can show, as a VScript object (Xbox 360 port).', index)
    built.append('hud_vscripting.html')
    build_commands(feat_nodes, index)
    built.append('commands.html')
    built += build_entities(feat_nodes or [], index)
    build_crossplay(index)
    built.append('crossplay.html')
    build_pc_features(dev_index)
    build_dev_install(dev_index)
    build_dev_crossplay(dev_index)
    built += ['dev/pc_features.html', 'dev/pc_install.html', 'dev/crossplay_technical.html']
    if os.path.exists(SRC['cmdlist']):
        shutil.copyfile(SRC['cmdlist'], os.path.join(HERE, 'dev', 'console_commands.html'))
    else:
        write('dev/console_commands.html', page('dev/console_commands.html', 'Console commands',
                                            '<p class="muted">console_commands.html was not found in the project root.</p>'))
    build_index(index, built)
    build_dev_index(dev_index)
    built += ['index.html', 'dev/index.html']
    ok = verify(built) and verify_split(built)
    print('pages:', ', '.join(built + ['console_commands.html (copied)']))
    if WARNINGS:
        print('%d warning(s)' % len(WARNINGS))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
