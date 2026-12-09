"""
OneNote to Obsidian Sync Tool

Exports OneNote notebooks to Obsidian-compatible Markdown files via PowerShell COM automation.
Supports incremental sync with conflict resolution.

Usage:
    python onenote_to_obsidian.py                    # Full sync (all notebooks)
    python onenote_to_obsidian.py --dry-run          # Preview changes
    python onenote_to_obsidian.py --notebooks "X"    # Specific notebooks
    python onenote_to_obsidian.py --vault-mode multi # Separate vaults per notebook
"""

import argparse
import base64
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

try:
    import defusedxml.ElementTree as ET
except ImportError:
    print("ERROR: 'defusedxml' is required for safe XML parsing.")
    print("Install with: pip install defusedxml")
    sys.exit(1)

from bs4 import BeautifulSoup

# ============================================================================
# Constants
# ============================================================================

NS = {'one': 'http://schemas.microsoft.com/office/onenote/2013/onenote'}
SYNC_STATE_FILE = '.sync_state.json'
SYNC_STATE_VERSION = 1
ATTACHMENTS_FOLDER = '_attachments'


# ============================================================================
# CLI
# ============================================================================

def parse_args():
    parser = argparse.ArgumentParser(
        description='Sync OneNote notebooks to Obsidian Markdown files.'
    )
    parser.add_argument(
        '--output-dir', type=Path, default=Path('./obsidian_export'),
        help='Output directory for the Obsidian vault (default: ./obsidian_export)'
    )
    parser.add_argument(
        '--notebooks', nargs='+', default=None,
        help='Specific notebook names to sync (default: all)'
    )
    parser.add_argument(
        '--exclude-notebooks', nargs='+', default=None, metavar='NOTEBOOK',
        help='Notebook names to exclude from sync (cannot be combined with --notebooks)'
    )
    parser.add_argument(
        '--vault-mode', choices=['single', 'multi'], default='single',
        help='single = one vault with all notebooks; multi = separate vault per notebook'
    )
    parser.add_argument(
        '--skip-images', action='store_true',
        help='Skip image extraction (text only, faster)'
    )
    parser.add_argument(
        '--dry-run', action='store_true',
        help='Show what would change without writing anything'
    )
    parser.add_argument(
        '--force-reexport', action='store_true',
        help='Re-export pages even if previously deleted from Obsidian'
    )
    parser.add_argument(
        '--force-reconvert', choices=['onenote', 'obsidian'], default=None,
        help='Re-convert all pages. "onenote" overwrites local files with fresh export; '
             '"obsidian" keeps local files but updates sync state to match them'
    )
    parser.add_argument(
        '--vision-ai', action='store_true',
        help='Enable Vision AI analysis of embedded images and PDFs. '
             'Creates AI summary notes in _ai_notes/ folders linked from the parent page.'
    )
    parser.add_argument(
        '--vision-ai-force', action='store_true',
        help='Re-run Vision AI analysis even for previously analyzed attachments'
    )
    parser.add_argument(
        '--ai-tags', action='store_true',
        help='Use Claude AI to generate semantic topic tags for each substantive page'
    )
    parser.add_argument(
        '--ai-tags-force', action='store_true',
        help='Re-tag pages even if content has not changed since last tagging'
    )
    parser.add_argument(
        '--no-entities', action='store_true',
        help='Skip biomedical entity extraction (runs by default when dictionaries are built)'
    )
    parser.add_argument(
        '--entities-force', action='store_true',
        help='Re-extract entities even if content has not changed'
    )
    parser.add_argument(
        '--no-entity-index', action='store_true',
        help='Skip entity index generation'
    )
    parser.add_argument(
        '--dataview', action='store_true',
        help='Use Dataview mode: entities in YAML frontmatter + entity index pages. '
             'Without this flag, entities are linked as native [[wikilinks]] in body text.'
    )
    parser.add_argument(
        '--orphan-action', choices=['keep', 'drop', 'delete'], default='keep',
        help='What to do when a synced page disappears from OneNote. '
             '"keep" marks it orphaned in state and keeps the vault file (default); '
             '"drop" removes it from sync tracking but leaves the vault file untouched; '
             '"delete" removes the vault file and the tracking entry.'
    )
    return parser.parse_args()


# ============================================================================
# Sync State
# ============================================================================

def load_sync_state(output_dir: Path) -> dict:
    path = output_dir / SYNC_STATE_FILE
    if not _path_exists_safe(path):
        return {'version': SYNC_STATE_VERSION, 'last_sync': None, 'pages': {}}
    try:
        data = json.loads(_read_text_safe(path))
    except (json.JSONDecodeError, OSError) as e:
        print(f"  WARNING: Corrupt sync state, starting fresh: {e}", file=sys.stderr)
        return {'version': SYNC_STATE_VERSION, 'last_sync': None, 'pages': {}}

    # Schema validation - check required structure
    if not isinstance(data, dict):
        print(f"  WARNING: Sync state is not a dict, starting fresh", file=sys.stderr)
        return {'version': SYNC_STATE_VERSION, 'last_sync': None, 'pages': {}}

    if data.get('version') != SYNC_STATE_VERSION:
        print(f"  WARNING: Sync state version mismatch, starting fresh", file=sys.stderr)
        return {'version': SYNC_STATE_VERSION, 'last_sync': None, 'pages': {}}

    if not isinstance(data.get('pages'), dict):
        print(f"  WARNING: Sync state 'pages' is not a dict, starting fresh", file=sys.stderr)
        return {'version': SYNC_STATE_VERSION, 'last_sync': None, 'pages': {}}

    return data


def save_sync_state(state: dict, output_dir: Path):
    """Save sync state atomically via temp file.

    Note: Concurrent runs are NOT supported. While Path.replace() provides
    atomic file replacement on the same filesystem, it's not multi-process safe
    on Windows when the target file exists. Running multiple instances simultaneously
    may cause state corruption. Consider adding file locking via msvcrt if
    concurrent sync becomes a requirement.
    """
    state['last_sync'] = datetime.now(timezone.utc).isoformat()
    path = output_dir / SYNC_STATE_FILE
    tmp_path = path.with_suffix('.json.tmp')
    _write_text_safe(tmp_path, json.dumps(state, indent=2, ensure_ascii=False))
    os.replace(_win_safe_path(tmp_path), _win_safe_path(path))


def page_key(page_id: str) -> str:
    return hashlib.sha256(page_id.encode()).hexdigest()[:16]


def _win_safe_path(path: Path) -> str:
    """Return path string with Windows extended-length prefix to support paths over 259 chars."""
    s = str(path.resolve())
    return '\\\\?\\' + s if sys.platform == 'win32' and not s.startswith('\\\\?\\') else s


def _mkdir_safe(path: Path, exist_ok: bool = False) -> None:
    os.makedirs(_win_safe_path(path), exist_ok=exist_ok)


def _write_bytes_safe(path: Path, data: bytes) -> None:
    with open(_win_safe_path(path), 'wb') as f:
        f.write(data)


def _write_text_safe(path: Path, text: str, encoding: str = 'utf-8') -> None:
    with open(_win_safe_path(path), 'w', encoding=encoding) as f:
        f.write(text)


def _retire_colliding_entity_stub(full_path: Path, output_dir) -> None:
    """Delete a duplicate _entity_index/<type>/<Name>.md stub when a real
    page with the same title has just been synced from OneNote.

    Entity-index stubs are auto-generated placeholders the 2nd-brain ingest
    pipeline creates whenever some note mentions an entity name not yet
    indexed. If a real, synced OneNote page later shares that exact title,
    the stub becomes a redundant, disconnected duplicate: Obsidian resolves
    bare [[Name]] wikilinks by basename, so having both makes that
    resolution ambiguous, and the stub is never the more useful of the two.

    Deletion is scoped strictly to files under _entity_index/, matched only
    on an exact basename, and is a pure no-op if _entity_index/ isn't found
    at the expected location — this must never affect synced content or
    block a sync run.
    """
    entity_index_root = Path(output_dir) / '_entity_index'
    if not entity_index_root.is_dir():
        return

    stem = full_path.stem
    try:
        type_dirs = [d for d in entity_index_root.iterdir() if d.is_dir()]
    except OSError:
        return

    for type_dir in type_dirs:
        stub_path = type_dir / f'{stem}.md'
        if not stub_path.exists():
            continue
        try:
            stub_path.unlink()
            safe_print(f'  [entity-index] retired duplicate stub: {stub_path.relative_to(Path(output_dir))}')
        except OSError as exc:
            safe_print(f'  [entity-index] could not retire stub {stub_path.name}: {exc}')


def _read_text_safe(path: Path, encoding: str = 'utf-8') -> str:
    with open(_win_safe_path(path), encoding=encoding) as f:
        return f.read()


def _read_bytes_safe(path: Path) -> bytes:
    with open(_win_safe_path(path), 'rb') as f:
        return f.read()


def _path_exists_safe(path: Path) -> bool:
    return os.path.exists(_win_safe_path(path))


def file_hash(filepath: Path) -> str:
    if not _path_exists_safe(filepath):
        return ''
    return hashlib.sha256(_read_bytes_safe(filepath)).hexdigest()[:16]


def file_hash_if_modified(filepath: Path, stored_hash: str, stored_mtime: float | None) -> str:
    """Only compute hash if file mtime changed since last sync. Returns current hash."""
    if not _path_exists_safe(filepath):
        return ''
    current_mtime = os.stat(_win_safe_path(filepath)).st_mtime
    if stored_mtime is not None and current_mtime == stored_mtime:
        return stored_hash
    return file_hash(filepath)


# ============================================================================
# PowerShell COM Export
# ============================================================================

# OneNote page IDs are opaque strings containing GUIDs, braces, paths, and hex.
# Only these characters should ever appear in a valid page ID.
_SAFE_PAGE_ID_CHARS = set(
    'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'
    '0123456789-{}/ ._:'
)


def _validate_page_id(page_id: str) -> str:
    """Validate that a page ID contains only safe characters for PowerShell embedding.

    Raises ValueError if the ID contains unexpected characters that could
    enable command injection.
    """
    if not page_id or len(page_id) > 500:
        raise ValueError(f"Invalid page ID length: {len(page_id) if page_id else 0}")
    unsafe = set(page_id) - _SAFE_PAGE_ID_CHARS
    if unsafe:
        raise ValueError(
            f"Page ID contains unsafe characters: {unsafe!r} in '{page_id[:50]}...'"
        )
    # Block PowerShell metacharacters that could escape the double-quoted string
    for dangerous in ('$(', '`', '"', '\n', '\r', ';', '&', '|'):
        if dangerous in page_id:
            raise ValueError(
                f"Page ID contains PowerShell metacharacter: {dangerous!r}"
            )
    return page_id


def generate_export_script(temp_dir: Path, page_ids: list[str] | None = None,
                           publish_ink: bool = False) -> str:
    """Generate a PowerShell script that exports hierarchy and page content.

    If publish_ink is True, pages containing ink are also published as PDF
    for Vision AI transcription (within the same COM session).
    """
    # Use single-quoted string in PowerShell (no variable/subexpression expansion)
    temp_dir_ps = str(temp_dir).replace("'", "''")

    # Ink detection and optional PDF publish within the same COM session
    if publish_ink:
        ink_block = '''
        if ($pageXml -match "InkDrawing|InkParagraph") {
            try {
                $onenote.Publish($currentPageId, "$exportDir\\$hash`_ink.pdf", 3, "")
                Write-Output "INK:$hash"
            } catch {
                Write-Output "INK_ERROR:$hash`:$($_.Exception.Message)"
            }
        }'''
    else:
        ink_block = '''
        if ($pageXml -match "InkDrawing|InkParagraph") {
            Write-Output "INK:$hash"
        }'''

    if page_ids:
        validated_ids = [_validate_page_id(pid) for pid in page_ids]
        page_id_list = '\n'.join(f'    "{pid}"' for pid in validated_ids)
        page_export_block = f'''
$pageIds = @(
{page_id_list}
)
$count = 0
foreach ($pageId in $pageIds) {{
    $count++
    $currentPageId = $pageId
    try {{
        [string]$pageXml = ""
        $onenote.GetPageContent($pageId, [ref]$pageXml, 1)
        $hash = [System.BitConverter]::ToString(
            [System.Security.Cryptography.SHA256]::Create().ComputeHash(
                [System.Text.Encoding]::UTF8.GetBytes($pageId)
            )
        ).Replace("-","").Substring(0,16).ToLower()
        $filename = "$exportDir\\$hash.xml"
        [System.IO.File]::WriteAllText($filename, $pageXml, [System.Text.Encoding]::UTF8)
        Write-Output "PROGRESS:$count/$($pageIds.Count)"{ink_block}
    }} catch {{
        Write-Output "ERROR:$pageId`:$($_.Exception.Message)"
    }}
}}
'''
    else:
        page_export_block = f'''
[xml]$doc = $hierarchy
$nsm = New-Object System.Xml.XmlNamespaceManager($doc.NameTable)
$nsm.AddNamespace("one", "http://schemas.microsoft.com/office/onenote/2013/onenote")
$pages = $doc.SelectNodes("//one:Page", $nsm)
$count = 0
foreach ($page in $pages) {{
    $count++
    $currentPageId = $page.ID
    try {{
        [string]$pageXml = ""
        $onenote.GetPageContent($page.ID, [ref]$pageXml, 1)
        $hash = [System.BitConverter]::ToString(
            [System.Security.Cryptography.SHA256]::Create().ComputeHash(
                [System.Text.Encoding]::UTF8.GetBytes($page.ID)
            )
        ).Replace("-","").Substring(0,16).ToLower()
        $filename = "$exportDir\\$hash.xml"
        [System.IO.File]::WriteAllText($filename, $pageXml, [System.Text.Encoding]::UTF8)
        Write-Output "PROGRESS:$count/$($pages.Count):$($page.name)"{ink_block}
    }} catch {{
        Write-Output "ERROR:$($page.ID):$($_.Exception.Message)"
    }}
}}
'''

    return f'''[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$onenote = New-Object -ComObject OneNote.Application
$exportDir = '{temp_dir_ps}'

# Export hierarchy
[string]$hierarchy = ""
$onenote.GetHierarchy("", 4, [ref]$hierarchy)
[System.IO.File]::WriteAllText("$exportDir\\hierarchy.xml", $hierarchy, [System.Text.Encoding]::UTF8)
Write-Output "HIERARCHY_DONE"

# Export pages
{page_export_block}
Write-Output "DONE"
'''


def safe_print(text, **kwargs):
    """Print with fallback for encoding errors on Windows console."""
    try:
        print(text, **kwargs)
    except UnicodeEncodeError:
        print(text.encode('ascii', errors='replace').decode('ascii'), **kwargs)


def _sanitize_error_output(text: str) -> str:
    """Redact sensitive paths from error messages to prevent information disclosure."""
    text = re.sub(r'[A-Za-z]:\\Users\\[^\\]+', r'C:\\Users\\<USER>', text)
    text = re.sub(r'OneDrive - [^\\]+', 'OneDrive', text)
    text = re.sub(r'\\\\[^\\]+\\[^\\]+', r'\\\\<SERVER>\\<SHARE>', text)
    text = re.sub(r'AppData\\Local\\Temp\\[^\\]+', r'AppData\\Local\\Temp\\<SESSION>', text)
    return text


def run_powershell_export(temp_dir: Path, page_ids: list[str] | None = None,
                          publish_ink: bool = False, timeout: int = 3600) -> tuple[list[str], int]:
    """Run PowerShell export script, return (errors, ink_page_count).

    Args:
        temp_dir: Directory for temporary XML files
        page_ids: List of page IDs to export (None = all pages)
        publish_ink: Whether to publish ink pages as PDFs
        timeout: Maximum time in seconds to wait for export (default: 3600 = 1 hour)

    Returns:
        Tuple of (error_messages, ink_page_count)

    Raises:
        subprocess.TimeoutExpired: If export exceeds timeout
    """
    script = generate_export_script(temp_dir, page_ids, publish_ink=publish_ink)
    script_path = temp_dir / 'export.ps1'
    script_path.write_text(script, encoding='utf-8')

    process = subprocess.Popen(
        ['powershell', '-ExecutionPolicy', 'Bypass', '-File', str(script_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='replace'
    )

    errors = []
    ink_count = 0
    try:
        for line in process.stdout:
            line = line.strip()
            if line.startswith('PROGRESS:'):
                parts = line[9:].split(':', 1)
                name = parts[1] if len(parts) > 1 else ''
                safe_print(f'\r  Exporting pages {parts[0]} {name[:50]:<50}', end='', flush=True)
            elif line.startswith('INK:'):
                ink_count += 1
            elif line.startswith('INK_ERROR:'):
                safe_print(f'\n  [!] Ink PDF publish failed: {line[10:]}', file=sys.stderr)
            elif line.startswith('ERROR:'):
                errors.append(line[6:])
            elif line == 'HIERARCHY_DONE':
                safe_print('  Hierarchy exported.')
            elif line == 'DONE':
                safe_print('\n  Export complete.')

        # Wait for process to complete with timeout
        process.wait(timeout=timeout)

    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        safe_print(f'\n  ERROR: PowerShell export timed out after {timeout}s', file=sys.stderr)
        raise

    if process.returncode != 0:
        stderr = process.stderr.read()
        stderr_safe = _sanitize_error_output(stderr)
        safe_print(f'  PowerShell warnings: {stderr_safe[:200]}', file=sys.stderr)

    return errors, ink_count



# ============================================================================
# Hierarchy Parsing
# ============================================================================

def parse_hierarchy(hierarchy_path: Path) -> list[dict]:
    """Parse hierarchy XML into structured notebook list."""
    tree = ET.parse(hierarchy_path)
    root = tree.getroot()

    notebooks = []
    for nb_elem in root.findall('one:Notebook', NS):
        notebook = {
            'name': nb_elem.get('name'),
            'sections': [],
            'section_groups': []
        }
        _parse_container(nb_elem, notebook)
        notebooks.append(notebook)

    return notebooks


def _parse_container(elem, container):
    """Recursively parse section groups and sections."""
    for sg in elem.findall('one:SectionGroup', NS):
        if sg.get('isRecycleBin') == 'true' or sg.get('name') == 'OneNote_RecycleBin':
            continue
        group = {'name': sg.get('name'), 'sections': [], 'section_groups': []}
        _parse_container(sg, group)
        container['section_groups'].append(group)

    for sec in elem.findall('one:Section', NS):
        section = {'name': sec.get('name'), 'pages': []}
        for page in sec.findall('one:Page', NS):
            section['pages'].append({
                'id': page.get('ID'),
                'name': (page.get('name') or 'Untitled').strip(),
                'level': int(page.get('pageLevel', '1')),
                'created': page.get('dateTime', ''),
                'modified': page.get('lastModifiedTime', ''),
            })
        container['sections'].append(section)


def collect_all_pages(
    notebooks: list[dict],
    notebook_filter: list[str] | None = None,
    notebook_exclude: list[str] | None = None,
) -> list[dict]:
    """Flatten hierarchy into list of pages with path info."""
    pages = []

    for nb in notebooks:
        if notebook_filter and nb['name'] not in notebook_filter:
            continue
        if notebook_exclude and nb['name'] in notebook_exclude:
            continue
        _collect_from_container(nb, nb['name'], pages)

    return pages


def _collect_from_container(container, path_prefix: str, pages: list):
    for sg in container.get('section_groups', []):
        sg_path = f"{path_prefix}/{sg['name']}"
        _collect_from_container(sg, sg_path, pages)

    for sec in container.get('sections', []):
        sec_path = f"{path_prefix}/{sec['name']}"
        parent_stack = []  # stack of (name, index_in_pages)
        for page in sec['pages']:
            level = page['level']
            while len(parent_stack) >= level:
                parent_stack.pop()
            parent_name = parent_stack[-1][0] if parent_stack else None
            parent_idx = parent_stack[-1][1] if parent_stack else None

            ancestor_names = [entry[0] for entry in parent_stack]

            page_entry = {
                **page,
                'section_path': sec_path,
                'parent_page': parent_name,
                'ancestor_names': ancestor_names,
                'children': [],
            }
            current_idx = len(pages)
            pages.append(page_entry)

            # Register as child of parent
            if parent_idx is not None:
                pages[parent_idx]['children'].append(page['name'])

            parent_stack.append((page['name'], current_idx))


# ============================================================================
# Markdown Conversion
# ============================================================================

def _extract_authorship(root, ns) -> dict:
    """Extract author, contributors, and last_modified_by from page XML.

    Returns dict with keys: author, contributors, last_modified_by, last_modified_at
    """
    # Collect all (author, creationTime) and (lastModifiedBy, lastModifiedTime) from OE elements
    authors_with_time = []  # (name, timestamp)
    modifiers_with_time = []  # (name, timestamp)

    for oe in root.iter(f'{{{ns["one"]}}}OE'):
        author = oe.get('author')
        created = oe.get('creationTime', '')
        if author:
            authors_with_time.append((author, created))

        modifier = oe.get('lastModifiedBy')
        modified = oe.get('lastModifiedTime', '')
        if modifier:
            modifiers_with_time.append((modifier, modified))

    # Page-level lastModifiedBy (most authoritative for "last editor")
    page_modifier = root.get('lastModifiedBy', '')
    page_modified_time = root.get('lastModifiedTime', '')

    # Determine original author: the name associated with the earliest creationTime
    author = ''
    if authors_with_time:
        # Sort by timestamp, pick earliest
        with_times = [(name, ts) for name, ts in authors_with_time if ts]
        if with_times:
            with_times.sort(key=lambda x: x[1])
            author = with_times[0][0]
        else:
            author = authors_with_time[0][0]

    # Collect all unique contributor names (preserving first-seen order)
    seen = set()
    contributors = []
    for name, _ in authors_with_time + modifiers_with_time:
        if name and name not in seen:
            seen.add(name)
            contributors.append(name)

    # Last modified by
    last_modified_by = page_modifier or (modifiers_with_time[-1][0] if modifiers_with_time else '')
    last_modified_at = page_modified_time or (modifiers_with_time[-1][1] if modifiers_with_time else '')

    return {
        'author': author,
        'contributors': contributors,
        'last_modified_by': last_modified_by,
        'last_modified_at': last_modified_at,
    }


def _extract_tags(root, ns) -> list[str]:
    """Extract OneNote tags from page XML as a list of tag names.

    OneNote uses <one:TagDef> to define tag index→name mappings (e.g. "To Do", "Important"),
    and <one:Tag> on OE elements to reference them by index. The built-in "To Do" tags
    are handled as checkboxes already, so we exclude index 0 (typically the checkbox tag).
    """
    # Build tag index → name map from TagDef elements
    tag_defs = {}
    for tag_def in root.findall('one:TagDef', ns):
        idx = tag_def.get('index')
        name = tag_def.get('name', '')
        tag_type = tag_def.get('type', '')
        if idx and name:
            # Skip the To-Do/checkbox tag (type=0 or name "To Do") — already rendered as checkboxes
            if tag_type == '0' or name.lower() == 'to do':
                continue
            tag_defs[idx] = name

    if not tag_defs:
        return []

    # Collect all tags used on OE elements
    used_tags = set()
    for tag_elem in root.iter(f'{{{ns["one"]}}}Tag'):
        idx = tag_elem.get('index')
        if idx in tag_defs:
            used_tags.add(tag_defs[idx])

    # Convert to Obsidian-friendly tag format (lowercase, spaces→hyphens)
    result = []
    for tag_name in sorted(used_tags):
        slug = tag_name.lower().replace(' ', '-')
        # Remove characters not valid in Obsidian tags
        slug = re.sub(r'[^a-z0-9_/\-]', '', slug)
        if slug:
            result.append(slug)

    return result


_MONOSPACE_FONTS = frozenset({
    'consolas', 'courier', 'courier new', 'lucida console',
    'source code pro', 'fira code', 'jetbrains mono',
    'cascadia code', 'cascadia mono', 'monospace',
})


def convert_page_xml(xml_path: Path, page_info: dict, skip_images: bool = False,
                     page_id_map: dict | None = None) -> tuple[str, dict, bool]:
    """Convert OneNote page XML to Markdown string + dict of images + has_ink flag."""
    global _current_page_id_map, _current_checkbox_tag_indices, _current_monospace_styles
    _current_page_id_map = page_id_map
    try:
        return _convert_page_xml_inner(xml_path, page_info, skip_images)
    finally:
        _current_page_id_map = None
        _current_checkbox_tag_indices = set()
        _current_monospace_styles = set()


def _extract_ink_recognized_text(ink_paragraphs, ns) -> str:
    """Extract recognizedText from InkWord elements as plain text."""
    paragraphs = []
    for ink_para in ink_paragraphs:
        words = []
        for ink_word in ink_para.findall('one:InkWord', ns):
            recognized = ink_word.get('recognizedText', '')
            if recognized:
                words.append(recognized)
        if words:
            paragraphs.append(' '.join(words))
    return '\n\n'.join(paragraphs)


def _convert_page_xml_inner(xml_path: Path, page_info: dict, skip_images: bool) -> tuple[str, dict, bool]:
    """Inner conversion logic for convert_page_xml."""
    tree = ET.parse(xml_path)
    root = tree.getroot()

    ns_uri = 'http://schemas.microsoft.com/office/onenote/2013/onenote'
    ns = {'one': ns_uri}

    # Build style map from QuickStyleDefs
    style_map = {}
    monospace_styles = set()
    for style_def in root.findall('one:QuickStyleDef', ns):
        idx = style_def.get('index')
        name = style_def.get('name', 'p')
        style_map[idx] = name
        font = (style_def.get('font') or '').lower()
        if font and any(mono in font for mono in _MONOSPACE_FONTS):
            monospace_styles.add(idx)

    global _current_monospace_styles
    _current_monospace_styles = monospace_styles

    global _current_checkbox_tag_indices
    _current_checkbox_tag_indices = set()
    for tag_def in root.findall('one:TagDef', ns):
        tag_type = tag_def.get('type', '')
        tag_name = tag_def.get('name', '')
        if tag_type == '0' or tag_name.lower() == 'to do':
            idx = tag_def.get('index')
            if idx:
                _current_checkbox_tag_indices.add(idx)

    # Get title
    title = page_info['name']
    title_elem = root.find('.//one:Title//one:T', ns)
    if title_elem is not None and title_elem.text:
        title = _extract_cdata_text(title_elem.text)

    # Extract authorship info
    authorship = _extract_authorship(root, ns)

    # Build frontmatter
    lines = ['---']
    lines.append(f'title: "{title.replace(chr(34), chr(39))}"')
    if authorship['author']:
        lines.append(f'author: "{authorship["author"]}"')
    if authorship['contributors'] and len(authorship['contributors']) > 1:
        lines.append('contributors:')
        for contributor in authorship['contributors']:
            lines.append(f'  - "{contributor}"')
    if authorship['last_modified_by']:
        lines.append(f'last_modified_by: "{authorship["last_modified_by"]}"')
    if authorship['last_modified_at']:
        lines.append(f'last_modified_at: {authorship["last_modified_at"]}')
    if page_info.get('created'):
        lines.append(f'created: {page_info["created"]}')
    if page_info.get('modified'):
        lines.append(f'modified: {page_info["modified"]}')
    lines.append('source: OneNote')

    # Notebook and section from section_path (Feature 3)
    section_path = page_info.get('section_path', '')
    if section_path:
        parts = section_path.strip('/').split('/')
        if parts:
            lines.append(f'notebook: "{parts[0]}"')
        if len(parts) > 1:
            lines.append(f'section: "{"/".join(parts[1:])}"')

    if page_info.get('parent_page'):
        parent_display = page_info.get('parent_display_name', page_info['parent_page'])
        safe_parent = parent_display.replace('"', "'")
        lines.append(f'parent: "[[{safe_parent}]]"')

    # Children backlinks (Feature 4)
    children_display = page_info.get('children_display_names', page_info.get('children', []))
    if children_display:
        lines.append('children:')
        for child_display in children_display:
            safe_child = child_display.replace('"', "'")
            lines.append(f'  - "[[{safe_child}]]"')

    # Tags from OneNote (Feature 1)
    page_tags = _extract_tags(root, ns)
    if page_tags:
        lines.append('tags:')
        for tag in page_tags:
            lines.append(f'  - "{tag}"')

    lines.append('---')
    lines.append('')
    lines.append(f'# {title}')
    lines.append('')

    # Process all outlines
    images = {}
    for outline in root.findall('one:Outline', ns):
        oe_children = outline.find('one:OEChildren', ns)
        if oe_children is not None:
            content = _convert_oe_children(oe_children, ns, style_map, images, skip_images, 0)
            lines.append(content)
            lines.append('')

    # Also check for outlines that have direct OE children (no OEChildren wrapper)
    for outline in root.findall('one:Outline', ns):
        if outline.find('one:OEChildren', ns) is None:
            for oe in outline.findall('one:OE', ns):
                line = _convert_oe(oe, ns, style_map, images, skip_images, 0)
                if line:
                    lines.append(line)
            lines.append('')

    # Detect and extract handwritten ink content
    ink_paragraphs = root.findall('one:InkParagraph', ns)
    ink_drawings = root.findall('one:InkDrawing', ns)
    has_ink = bool(ink_paragraphs or ink_drawings)

    if has_ink:
        ink_text = _extract_ink_recognized_text(ink_paragraphs, ns) if ink_paragraphs else ''
        lines.append('')
        lines.append('---')
        lines.append('')
        lines.append('## Handwritten Notes')
        lines.append('')
        if ink_text:
            lines.append(ink_text)
        else:
            lines.append('*(Handwritten content — use `--vision-ai` to transcribe)*')
        lines.append('')

    markdown = '\n'.join(lines)
    markdown = re.sub(r'\n{3,}', '\n\n', markdown)
    markdown = _HASH_SEP_RE.sub('---', markdown)
    # Convert OneNote citation format "From <[URL](URL)\>" to markdown source link
    markdown = re.sub(
        r'From <\[([^\]]+)\]\((.+?)\)\\?>',
        r'Source: [\1](\2)',
        markdown,
    )
    # Rescue undetected code: consecutive escaped lines that look like R/Python code
    markdown = _rescue_code_blocks(markdown)
    # Absorb multi-line function-call continuations that surround a fence
    # (either dangling after `%>%` / `+` / `,`, or a call head opened just
    # before a fence). Must run before adjacent-fence merging so the merge
    # sees a maximally-inclusive block.
    markdown = _absorb_fence_continuations(markdown)
    # Collapse adjacent same-language fences that OneNote fragmented across
    # empty or non-monospace paragraphs (common on long dplyr pipelines).
    markdown = _merge_adjacent_fences(markdown)
    return markdown, images, has_ink


_CODE_RESCUE_RE = re.compile(
    # R assignment: `x <- ...` OR `x<-...` (tidyverse often omits the space).
    r'\w+\s*<-'
    # Also `)` or `]]` before `<-`: `Idents(seurat) <-`, `x[["k"]] <-`.
    # Rescue runs after markdown escapes have been applied, so `]]` may
    # appear as `\]\]` — accept both.
    r'|\)\s*<-|(?:\]\]|\\\]\\\])\s*<-'
    r'|%>%|\|>'   # magrittr pipe or base R native pipe
    r'|\bc\('
    r'|\blibrary\('
    r'|\bimport\s'
    r'|\bdef\s'
    r'|\bfunction\s*\('
    r'|\\#.*\\#'
    # Shell/CLI commands
    r'|^\s*\$\s*(git|conda|mamba|pip|ssh|scp|cd|ls|mkdir)\s'
    r'|^\s*(git\s+(clone|pull|push|add|commit|config|checkout))'
    r'|^\s*(conda|mamba)\s+(install|create|activate|env)'
    r'|^\s*pip\s+install'
    r'|^\s*ssh\s+'
    # R-specific
    r'|^\s*\w+::\w+\('
    r'|\bggplot\('
    r'|\bgeom_'
    r'|\baes\('
    r'|\bmutate\('
    r'|\bfilter\('
    r'|\bsummarise?\('
    r'|\bselect\('
    r'|\bgroup_by\('
    r'|\barrange\(',
    re.MULTILINE,
)


# Language detection: R is the default for this vault. A non-R language is
# only chosen when the note author signals it explicitly (# lang: X or a
# shebang) or when the block carries a strong structural cue for another
# language (Python def/import, shell verbs, SQL, YAML, JSON).
_LANG_HINT_RE = re.compile(
    r'^\s*(?:#|//|--)\s*lang(?:uage)?\s*[:=]\s*([A-Za-z]+)',
    re.IGNORECASE | re.MULTILINE,
)
_SHEBANG_RE = re.compile(r'^\s*#!\s*(?:/usr/bin/env\s+|\S*/)?(\w+)', re.MULTILINE)

_CODE_LANG_PYTHON = re.compile(
    r'^\s*(?:import\s+\w+'
    r'|from\s+[\w.]+\s+import\b'
    r'|def\s+\w+\s*\('
    r'|class\s+\w+\s*[\(:])',
    re.MULTILINE,
)
_CODE_LANG_BASH = re.compile(
    r'^\s*\$\s+\S'
    r'|^\s*(?:git|conda|mamba|pip|ssh|scp|docker|kubectl|curl|wget|bash|sudo|apt|make|cmake|npm|jupyter|Rscript)\s',
    re.MULTILINE,
)
_CODE_LANG_SQL = re.compile(
    r'\bSELECT\b[\s\S]{1,200}?\bFROM\b'
    r'|\b(?:INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|CREATE\s+(?:TABLE|VIEW|INDEX)|WITH\s+\w+\s+AS)\b',
    re.IGNORECASE,
)
_CODE_LANG_YAML = re.compile(
    r'\A(?:\s*(?:#[^\n]*\n|---\s*\n))*\s*[A-Za-z_][\w.-]*\s*:\s*(?:\S[^\n]*|\n\s+[-A-Za-z_])',
)
_CODE_LANG_JSON = re.compile(r'\A\s*[\[{][\s\S]*"[\w-]+"\s*:', re.DOTALL)

_LANG_ALIASES = {
    'py': 'python',
    'python3': 'python',
    'sh': 'bash',
    'shell': 'bash',
    'zsh': 'bash',
    'ps1': 'powershell',
    'js': 'javascript',
    'ts': 'typescript',
    'rscript': 'r',
    'rlang': 'r',
}


def _detect_code_lang(lines: list[str]) -> str:
    """Return the fenced-code language tag for a block of code lines.

    Defaults to 'r' unless a different language is clearly signaled: either
    an explicit `# lang: X` comment / shebang from the note author, or a
    strong structural cue characteristic of another language.
    """
    text = '\n'.join(lines)

    # Tier 1: explicit author hint (highest priority).
    hint = _LANG_HINT_RE.search(text) or _SHEBANG_RE.search(text)
    if hint:
        lang = hint.group(1).lower()
        return _LANG_ALIASES.get(lang, lang)

    # Tier 2: strong non-R structural cues.
    if _CODE_LANG_PYTHON.search(text):
        return 'python'
    if _CODE_LANG_BASH.search(text):
        return 'bash'
    if _CODE_LANG_SQL.search(text):
        return 'sql'
    if _CODE_LANG_YAML.match(text):
        return 'yaml'
    if _CODE_LANG_JSON.match(text):
        return 'json'

    # Tier 3: default. This vault is R-first.
    return 'r'


# A single line matching this is confident-enough R code (or shell) that we
# rescue it into a fence on its own, so that wikification does not corrupt
# identifiers that happen to collide with vault page names (e.g. CPTAC,
# CEACAM5). Escaped underscores from _escape_md_text are tolerated because
# the pattern doesn't rely on `_` boundaries.
_STRONG_SINGLE_LINE_CODE_RE = re.compile(
    r'\S+\s*<-\s*[\w.]+\s*\('           # x <- func(
    r'|\S+\s*<-\s*c\('                  # x <- c(
    r'|\)\s*<-\s*\S'                    # func(x) <- val (S4 replacement)
    r'|\]\]\s*<-\s*\S'                  # x[["k"]] <- val (list assign)
    r'|%>%|\|>'                         # a pipe means it's a pipeline
    r'|\b\w+::\w+\s*\('                 # namespace call: pkg::func(
    r'|^\s*(?:git|conda|mamba|pip|Rscript|docker|kubectl)\s+\w+',
    re.MULTILINE,
)


def _rescue_code_blocks(markdown: str) -> str:
    """Detect consecutive lines with code patterns outside fences and wrap them."""
    if not _CODE_RESCUE_RE.search(markdown):
        return markdown
    lines = markdown.split('\n')
    result = []
    in_fence = False
    code_buf = []

    def _flush_code(buf):
        if len(buf) >= 2 or (len(buf) == 1 and _STRONG_SINGLE_LINE_CODE_RE.search(buf[0])):
            lang = _detect_code_lang(buf)
            result.append(f'```{lang}')
            for ln in buf:
                result.append(_unescape_code_line(ln))
            result.append('```')
        else:
            result.extend(buf)

    for line in lines:
        if line.startswith('```'):
            if code_buf:
                _flush_code(code_buf)
                code_buf = []
            in_fence = not in_fence
            result.append(line)
            continue

        if in_fence:
            result.append(line)
            continue

        # If the current buffer has an open paren/bracket/brace, any non-blank
        # non-fence line is very likely a continuation. This catches 2-space
        # indented dplyr / Seurat argument lists that no keyword heuristic
        # would otherwise recognise.
        buffer_open = code_buf and _bracket_balance('\n'.join(code_buf)) > 0
        if (_CODE_RESCUE_RE.search(line)
                or (code_buf and _looks_like_continuation(line))
                or (buffer_open and line.strip())):
            code_buf.append(line)
        else:
            if code_buf:
                _flush_code(code_buf)
                code_buf = []
            result.append(line)

    if code_buf:
        _flush_code(code_buf)

    return '\n'.join(result)


# Matches: ```<lang>\n<body>\n```  <blank-lines>  ```<same-lang>\n
# The `\1` backreference forces the two fences to declare the same language,
# so we never merge an R block into a Python block.
_ADJACENT_FENCE_RE = re.compile(
    r'```(\w*)\n([\s\S]*?)\n```[ \t]*\n(?:[ \t]*\n)+```\1[ \t]*\n',
)


def _merge_adjacent_fences(md: str) -> str:
    """Collapse consecutive same-language fenced blocks separated by blanks."""
    def _replace(m: re.Match) -> str:
        return f'```{m.group(1)}\n{m.group(2)}\n'
    prev = None
    while prev != md:
        prev = md
        md = _ADJACENT_FENCE_RE.sub(_replace, md)
    return md


# Lines ending in these tokens are almost certainly the head of a multi-line
# expression, not a complete statement. Trailing whitespace is tolerated.
_LINE_CONTINUES_RE = re.compile(r'(?:,|\+|%>%|\|>|<-|=|\(|\[|\{|\|\||\&\&)\s*$')

# Max distance in lines to search forward/backward when absorbing continuation
# lines into a fence. Guardrail against runaway absorption on pathological input.
_ABSORB_MAX_LINES = 30


def _bracket_balance(text: str) -> int:
    """Naive open-minus-close count for (), [], {}. Positive = more opens."""
    return (
        text.count('(') + text.count('[') + text.count('{')
        - text.count(')') - text.count(']') - text.count('}')
    )


def _looks_like_code_continuation(line: str) -> bool:
    """A line that reads as the middle or tail of a code expression."""
    stripped = line.strip()
    if not stripped:
        return False
    # Starts with a closing bracket, operator, or comma → definitely continuation.
    if stripped[0] in ')]},+|&':
        return True
    # Named-argument form: `key = value`, `key = value,`
    if re.match(r'^[\w.]+\s*=\s', stripped):
        return True
    # Deeply indented and containing at least one paren/operator token.
    # OneNote often uses NBSP (U+00A0) for code indentation, so treat that
    # the same as a leading space for continuation purposes.
    if (line.startswith(('  ', '\t', '\xa0\xa0'))
            and re.search(r'[(),+=]|%>%|::', stripped)):
        return True
    return False


def _absorb_fence_continuations(md: str) -> str:
    """Rescue orphan continuation lines around fenced code blocks.

    Walks lines with an explicit `in_fence` state so `\\`\\`\\`` markers are
    correctly identified as openers vs closers. Two operations:
      - **Head absorb** (opener path): if a fence opens right after
        non-fenced lines that look like the head of a code expression
        (open paren, trailing operator), those lines are pulled into the
        new fence.
      - **Tail absorb** (closer path): if a fence's content ends with an
        operator like `,`/`+`/`%>%` or has unbalanced brackets, subsequent
        non-fence lines are absorbed into the fence until the expression
        balances or a hard stop hits.
    """
    lines = md.split('\n')
    n = len(lines)
    result: list[str] = []
    i = 0
    in_fence = False
    content_start = 0  # index into `result` where current fence's content begins

    def _content_incomplete(content: str) -> bool:
        if not content.strip():
            return False
        if _bracket_balance(content) > 0:
            return True
        last_line = content.rstrip('\n').split('\n')[-1]
        return bool(_LINE_CONTINUES_RE.search(last_line))

    while i < n:
        line = lines[i]

        if line.startswith('```'):
            if not in_fence:
                # === Opener. Try head-absorb first.
                head_absorbed: list[str] = []
                r = len(result) - 1
                if r >= 0 and result[r].strip() == '':
                    r -= 1
                while r >= 0 and len(head_absorbed) < _ABSORB_MAX_LINES:
                    cand = result[r]
                    if cand.startswith('```') or cand.strip() == '':
                        break
                    if (_LINE_CONTINUES_RE.search(cand)
                            or _bracket_balance(cand) > 0):
                        head_absorbed.append(cand)
                        r -= 1
                        continue
                    break
                if head_absorbed:
                    result = result[: r + 1]
                    if result and result[-1].strip() != '':
                        result.append('')
                    result.append(line)  # opener
                    content_start = len(result)
                    for a in reversed(head_absorbed):
                        result.append(_unescape_code_line(a))
                else:
                    result.append(line)
                    content_start = len(result)
                in_fence = True
                i += 1
                continue

            # === Closer. Try tail-absorb before emitting the closer.
            content = '\n'.join(result[content_start:])
            if _content_incomplete(content):
                absorbed: list[str] = []
                j = i + 1
                if j < n and lines[j].strip() == '':
                    j += 1
                while j < n and len(absorbed) < _ABSORB_MAX_LINES:
                    nxt = lines[j]
                    if nxt.startswith('```'):
                        break
                    if nxt.strip() == '':
                        break
                    if not _looks_like_code_continuation(nxt):
                        break
                    absorbed.append(nxt)
                    combined = content + '\n' + '\n'.join(absorbed)
                    if (_bracket_balance(combined) <= 0
                            and not _LINE_CONTINUES_RE.search(absorbed[-1].strip())):
                        j += 1
                        break
                    j += 1
                if absorbed:
                    for a in absorbed:
                        result.append(_unescape_code_line(a))
                    i = j - 1  # will be incremented below
            result.append(line)  # closer
            in_fence = False
            i += 1
            continue

        # Regular (non-fence) line.
        result.append(line)
        i += 1
    return '\n'.join(result)


def _looks_like_continuation(line: str) -> bool:
    """Check if a line looks like continuation of a code block."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith(('\\#', '#')) and '(' not in stripped:
        return True
    if re.search(r'\b\w+\s*(<-|=)\s', stripped):
        return True
    if re.search(r'^\w[\w.]+\s*\(', stripped):
        return True
    # Deep indentation is a code cue only when the *content* itself is
    # indented, not when a prose paragraph has any leading whitespace.
    # NBSP (U+00A0) is included because OneNote uses it for code indentation.
    indent = len(line) - len(line.lstrip(' \t\xa0'))
    if indent >= 4 and stripped:
        # But require that the line ALSO carry another code hint, otherwise
        # a normal indented bullet body absorbs into a rescued code block.
        if re.search(r'[<>=(){};]|::|%>%|\|>', stripped):
            return True
    # Shell continuations: lines starting with common flags/args
    if re.search(r'^\s*(-\w|--\w)', stripped):
        return True
    # Pipe chains, closing parens, R formula continuations
    if stripped.startswith((')', ']', '}', '|', '+', '%>%', '||', '&&')):
        return True
    return False


def _unescape_code_line(line: str) -> str:
    """Remove markdown escaping from a code line.

    Order matters: `_escape_md_text` doubled every backslash before
    prefixing markdown-special chars, so we must undo the specific
    backslash+char sequences BEFORE collapsing the remaining `\\\\` pairs,
    otherwise `\\\\_` (an escaped backslash followed by escaped underscore
    from an original `\\_` R token) would first be misread as `\\` + `\\_`.
    """
    line = line.replace('\\#', '#')
    line = line.replace('\\_', '_')
    line = line.replace('\\*', '*')
    line = line.replace('\\[', '[')
    line = line.replace('\\]', ']')
    line = line.replace('\\`', '`')
    line = line.replace('\\>', '>')
    line = line.replace('\\<', '<')
    line = line.replace('\\~', '~')   # R formulas, lambda `~ .` shorthand
    # Restore literal backslashes last (regex escapes, Windows paths, R strings).
    line = line.replace('\\\\', '\\')
    return line


_CODE_LINE_SENTINEL = '\x00CODE\x00'


def _convert_oe_children(elem, ns, style_map, images, skip_images, indent) -> str:
    """Convert an OEChildren element to markdown."""
    lines = []
    list_counter = 0
    for oe in elem.findall('one:OE', ns):
        _list = oe.find('one:List', ns)
        if _list is not None and _list.find('one:Number', ns) is not None:
            list_counter += 1
        else:
            list_counter = 0

        line = _convert_oe(oe, ns, style_map, images, skip_images, indent, list_counter)
        if line is not None:
            lines.append(line)

        # Nested OEChildren within this OE
        nested = oe.find('one:OEChildren', ns)
        if nested is not None:
            nested_content = _convert_oe_children(nested, ns, style_map, images, skip_images, indent + 1)
            if nested_content:
                lines.append(nested_content)

    return _group_code_lines(lines)


def _group_code_lines(lines: list[str]) -> str:
    """Group consecutive code-sentinel lines into fenced code blocks.

    Blank lines between monospace paragraphs are absorbed into the code
    block (they are almost always OneNote-inserted paragraph breaks inside
    a logically single snippet), preventing spurious fence closures.
    """
    result = []
    code_block = []
    pending_blanks: list[str] = []

    def _flush_code():
        if code_block:
            # Skip fences whose only content is blank lines. A trailing
            # monospace-styled empty paragraph in OneNote would otherwise
            # produce an empty ```r```/``` block that fragments code
            # around it.
            if not any(ln.strip() for ln in code_block):
                code_block.clear()
                return
            lang = _detect_code_lang(code_block)
            result.append(f'```{lang}')
            result.extend(_unescape_code_line(ln) for ln in code_block)
            result.append('```')
            code_block.clear()

    for line in lines:
        if line.startswith(_CODE_LINE_SENTINEL):
            # Absorb any deferred blanks into the ongoing block (or drop them
            # if we're just starting a new one).
            if code_block:
                code_block.extend(pending_blanks)
            pending_blanks.clear()
            code_block.append(line[len(_CODE_LINE_SENTINEL):])
        elif line == '':
            # Defer: we don't yet know if this blank is a paragraph break or
            # an intra-code gap in OneNote's rendering.
            pending_blanks.append('')
        else:
            _flush_code()
            result.extend(pending_blanks)
            pending_blanks.clear()
            result.append(line)

    _flush_code()
    result.extend(pending_blanks)

    return '\n'.join(result)


def _convert_oe(oe_elem, ns, style_map, images, skip_images, indent, item_number: int = 1) -> str | None:
    """Convert a single OE element to a markdown line."""
    # Check for table
    table = oe_elem.find('one:Table', ns)
    if table is not None:
        return _convert_table(table, ns)

    # Check for image
    image = oe_elem.find('one:Image', ns)

    # Detect monospace-styled paragraph (code)
    style_idx = oe_elem.get('quickStyleIndex', '')
    is_monospace_para = style_idx in _current_monospace_styles

    # Get all text elements (there can be multiple T elements in one OE)
    text_parts = []
    for t_elem in oe_elem.findall('one:T', ns):
        if t_elem.text:
            if is_monospace_para:
                text_parts.append(_extract_cdata_text(t_elem.text))
            else:
                text_parts.append(_convert_cdata_html(t_elem.text))

    text = ''.join(text_parts)

    # Check for list
    list_elem = oe_elem.find('one:List', ns)
    bullet = list_elem.find('one:Bullet', ns) if list_elem is not None else None
    number = list_elem.find('one:Number', ns) if list_elem is not None else None

    # Check for tag (only render as checkbox if it's a To-Do/checkbox tag)
    tag = oe_elem.find('one:Tag', ns)
    is_checkbox_tag = (tag is not None and
                       tag.get('index', '') in _current_checkbox_tag_indices)

    # Determine style/heading
    style_name = style_map.get(style_idx, 'p')

    # Build the line
    prefix = ''
    indent_str = '  ' * indent

    if is_checkbox_tag:
        completed = tag.get('completed', 'false') == 'true'
        checkbox = '[x] ' if completed else '[ ] '
        prefix = f'{indent_str}- {checkbox}'
    elif bullet is not None:
        prefix = f'{indent_str}- '
    elif number is not None:
        prefix = f'{indent_str}{item_number}. '
    elif style_name in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
        level = int(style_name[1]) + 1  # h1 → ## (since title is #)
        prefix = '#' * level + ' '
    elif style_name == 'PageTitle':
        return None  # Already in frontmatter

    # Handle image
    if image is not None:
        if skip_images:
            return f'{prefix}{text} *(image omitted)*' if text else None
        img_md = _convert_image(image, ns, images)
        if img_md:
            if text:
                return f'{prefix}{text}\n\n{img_md}'
            return img_md

    # Handle embedded file (PDF, Word, Excel, etc.)
    inserted_file = oe_elem.find('one:InsertedFile', ns)
    if inserted_file is not None:
        file_md = _convert_inserted_file(inserted_file, ns, images)
        if file_md:
            if text:
                return f'{prefix}{text}\n{file_md}'
            return f'{prefix}{file_md}'

    # Skip empty lines that are just formatting artifacts
    if not text and not prefix:
        return ''

    # Monospace paragraph without special formatting → code line
    if is_monospace_para and not prefix and image is None:
        return f'{_CODE_LINE_SENTINEL}{text}'

    return f'{prefix}{text}'


_MD_ESCAPE_RE = re.compile(r'([\\`*_\[\]~#])')
# Only `>` (blockquote) needs a line-start escape here: `#` is already escaped
# by _MD_ESCAPE_RE above.
_MD_LINE_START_RE = re.compile(r'^(>)', re.MULTILINE)
_HASH_SEP_RE = re.compile(r'^(\\#){4,}\s*$', re.MULTILINE)


def _escape_md_text(text: str) -> str:
    """Escape markdown-special characters in literal text from OneNote."""
    text = _MD_ESCAPE_RE.sub(r'\\\1', text)
    text = _MD_LINE_START_RE.sub(r'\\\1', text)
    return text


def _convert_cdata_html(html_text: str) -> str:
    """Convert HTML-formatted CDATA text to markdown."""
    if not html_text or html_text.isspace():
        return ''

    if '<' not in html_text:
        return _escape_md_text(html.unescape(html_text))

    soup = BeautifulSoup(html_text, 'html.parser')
    return _process_html_node(soup)


# Module-level state set during convert_page_xml
_current_page_id_map = None
_current_checkbox_tag_indices = set()  # Tag indices that are To-Do (checkbox) tags
_current_monospace_styles = set()  # QuickStyleDef indices with monospace fonts


def _resolve_onenote_link(href: str, text: str) -> str:
    """Resolve a onenote:// URL to an Obsidian [[wikilink]] if possible."""
    if not _current_page_id_map or not href.lower().startswith('onenote:'):
        return f'[{text}]({href})'

    # OneNote URLs contain page GUIDs in the fragment or path
    # Format: onenote:...&page-id={GUID}... or onenote:#SectionName&page-id={GUID}
    page_id_match = re.search(r'page-id=\{?([^}&]+)\}?', href, re.IGNORECASE)
    if page_id_match:
        page_id = page_id_match.group(1)
        # Try exact match and with braces
        for candidate in (page_id, f'{{{page_id}}}'):
            if candidate in _current_page_id_map:
                page_name = _current_page_id_map[candidate]
                return f'[[{page_name}]]'

    # Also try section-id for section links
    section_id_match = re.search(r'section-id=\{?([^}&]+)\}?', href, re.IGNORECASE)
    if section_id_match and not page_id_match:
        # Section-only link — keep as text with note
        return f'{text} *(OneNote section link)*'

    # Couldn't resolve — keep original link text with marker
    return f'{text} *(unresolved OneNote link)*'


def _process_html_node(node) -> str:
    """Recursively process HTML nodes to markdown."""
    if isinstance(node, str):
        return _escape_md_text(node)

    if not hasattr(node, 'children'):
        return node.get_text() if hasattr(node, 'get_text') else str(node)

    if node.name == 'a':
        href = node.get('href', '')
        text = node.get_text()
        if href:
            if href.lower().startswith('onenote:'):
                return _resolve_onenote_link(href, text)
            return f'[{text}]({href})'
        return text

    if node.name == 'span':
        style = node.get('style', '')
        font_match = re.search(r'font-family\s*:\s*([^;]+)', style, re.IGNORECASE)
        if font_match:
            font_val = font_match.group(1).lower()
            is_monospace = any(f in font_val for f in _MONOSPACE_FONTS)
        else:
            is_monospace = False
        if is_monospace:
            raw_text = node.get_text()
            if not raw_text:
                return ''
            if '\n' in raw_text:
                # Multi-line monospace span → emit as a fenced code block so
                # Obsidian renders it monospace instead of leaking the raw
                # newlines back into prose formatting.
                lang = _detect_code_lang(raw_text.split('\n'))
                return f'\n```{lang}\n{raw_text}\n```\n'
            return f'`{raw_text}`'
        text = ''.join(_process_html_node(child) for child in node.children)
        if 'font-weight:bold' in style or 'font-weight: bold' in style:
            text = f'**{text}**'
        if 'font-style:italic' in style or 'font-style: italic' in style:
            text = f'*{text}*'
        if 'text-decoration:line-through' in style:
            text = f'~~{text}~~'
        return text

    if node.name == 'br':
        return '\n'

    # Default: process children
    return ''.join(_process_html_node(child) for child in node.children)


def _extract_cdata_text(html_text: str) -> str:
    """Extract plain text from CDATA HTML."""
    if '<' not in html_text:
        return html.unescape(html_text)
    soup = BeautifulSoup(html_text, 'html.parser')
    return html.unescape(soup.get_text())


def _convert_image(image_elem, ns, images: dict) -> str:
    """Extract image data and return markdown reference."""
    data_elem = image_elem.find('one:Data', ns)
    if data_elem is None or not data_elem.text:
        return ''

    try:
        image_data = base64.b64decode(data_elem.text.strip())
    except Exception:
        return ''

    content_hash = hashlib.sha256(image_data).hexdigest()[:12]
    filename = f'{content_hash}.png'
    images[filename] = image_data

    return f'![[{ATTACHMENTS_FOLDER}/{filename}]]'


_ONENOTE_CACHE_DIRS = None


def _is_safe_cache_path(path_str: str) -> bool:
    """Validate that a cache path points to an allowed OneNote cache directory."""
    global _ONENOTE_CACHE_DIRS
    if _ONENOTE_CACHE_DIRS is None:
        home = Path.home()
        _ONENOTE_CACHE_DIRS = [
            home / 'AppData' / 'Local' / 'Microsoft' / 'OneNote',
            home / 'AppData' / 'Local' / 'Temp',
            home / 'AppData' / 'Local' / 'Packages',  # UWP OneNote
        ]
    try:
        resolved = Path(path_str).resolve()
        return any(
            resolved == allowed or allowed in resolved.parents
            for allowed in _ONENOTE_CACHE_DIRS
        )
    except (ValueError, OSError):
        return False


def _convert_inserted_file(file_elem, ns, images: dict) -> str:
    """Extract an embedded file and return markdown link."""
    data_elem = file_elem.find('one:Data', ns)
    file_data = None

    if data_elem is not None and data_elem.text:
        try:
            file_data = base64.b64decode(data_elem.text.strip())
        except Exception:
            pass

    if file_data is None:
        cache_path = file_elem.get('pathCache', '')
        if cache_path and _is_safe_cache_path(cache_path) and _path_exists_safe(Path(cache_path)):
            try:
                file_data = _read_bytes_safe(Path(cache_path))
            except Exception:
                pass

    if file_data is None:
        return ''

    original_name = file_elem.get('preferredName') or file_elem.get('pathSource', '')
    if original_name:
        original_name = original_name.rsplit('\\', 1)[-1].rsplit('/', 1)[-1]

    if not original_name:
        content_hash = hashlib.sha256(file_data).hexdigest()[:12]
        original_name = f'{content_hash}.bin'

    safe_name = sanitize_filename(Path(original_name).stem)
    ext = Path(original_name).suffix.lower()
    content_hash = hashlib.sha256(file_data).hexdigest()[:8]
    filename = f'{safe_name}_{content_hash}{ext}'

    images[filename] = file_data
    if ext == '.pdf':
        return f'![[{ATTACHMENTS_FOLDER}/{filename}]]'
    return f'[[{ATTACHMENTS_FOLDER}/{filename}]]'


_CODE_HINT_RE = re.compile(
    r'(?:^|\s)(?:pip|mamba|conda|wget|curl|git|export|source|bash|python|npm|'
    r'apt|sudo|chmod|mkdir|cd|ls|cat|echo|grep|docker|ssh|scp|make|cmake|'
    r'jupyter|renv|Rscript)\b'
    r'|\$\w'
    r'|\$\('
    r'|^\s*#\s+\S',
    re.MULTILINE,
)


def _is_code_content(text: str) -> bool:
    """Heuristic: does this text look like code/shell commands?"""
    if not text.strip():
        return False
    lines = text.strip().split('\n')
    hints = _CODE_HINT_RE.findall(text)
    if len(lines) >= 2 and len(hints) >= 1:
        return True
    if len(hints) >= 2:
        return True
    return False


def _convert_table(table_elem, ns) -> str:
    """Convert OneNote table to markdown table.

    Detects single-cell tables used as code blocks and renders them
    as fenced code blocks instead.
    """
    rows = table_elem.findall('one:Row', ns)
    if not rows:
        return ''

    # Detect single-cell tables (code blocks in OneNote)
    if len(rows) == 1:
        cells = rows[0].findall('one:Cell', ns)
        non_empty_cells = []
        for cell in cells:
            texts = []
            for t in cell.findall('.//one:T', ns):
                if t.text:
                    texts.append(_extract_cdata_text(t.text))
            cell_text = '\n'.join(texts)
            if cell_text.strip():
                non_empty_cells.append(cell_text)
        if len(non_empty_cells) == 1 and _is_code_content(non_empty_cells[0]):
            code = non_empty_cells[0].strip()
            lang = _detect_code_lang(code.split('\n'))
            return f'```{lang}\n{code}\n```'

    has_header = table_elem.get('hasHeaderRow', 'false') == 'true'
    md_rows = []

    for row in rows:
        cells = row.findall('one:Cell', ns)
        cell_texts = []
        for cell in cells:
            texts = []
            for t in cell.findall('.//one:T', ns):
                if t.text:
                    texts.append(_convert_cdata_html(t.text))
            cell_text = ' '.join(texts).replace('|', '\\|').replace('\n', ' ')
            cell_texts.append(cell_text)
        md_rows.append('| ' + ' | '.join(cell_texts) + ' |')

    if md_rows:
        num_cols = md_rows[0].count('|') - 1
        separator = '| ' + ' | '.join(['---'] * max(num_cols, 1)) + ' |'
        insert_pos = 1 if has_header else 0
        md_rows.insert(insert_pos, separator)

    return '\n'.join(md_rows)


# ============================================================================
# File Path Utilities
# ============================================================================

_WINDOWS_RESERVED = frozenset({
    'CON', 'PRN', 'AUX', 'NUL',
    'COM1', 'COM2', 'COM3', 'COM4', 'COM5', 'COM6', 'COM7', 'COM8', 'COM9',
    'LPT1', 'LPT2', 'LPT3', 'LPT4', 'LPT5', 'LPT6', 'LPT7', 'LPT8', 'LPT9',
})


def sanitize_filename(name: str) -> str:
    """Remove characters invalid for file paths on Windows."""
    invalid_chars = r'<>"/\|?*'
    result = name
    result = result.replace(':', ' -')
    for ch in invalid_chars:
        result = result.replace(ch, '_')
    result = result.strip('. ')
    result = re.sub(r'  +', ' ', result)
    result = re.sub(r'_+', '_', result)
    result = result.strip()
    # Block Windows reserved device names
    if result.split('.')[0].upper() in _WINDOWS_RESERVED:
        result = f'_{result}'
    if len(result) > 100:
        result = result[:100]
    return result or 'Untitled'


def strip_parent_prefix(page_name: str, parent_name: str) -> str:
    """Strip redundant parent prefix from a child page name."""
    for sep in (': ', '_ ', '- ', ' - '):
        prefix = parent_name + sep
        if page_name.startswith(prefix):
            stripped = page_name[len(prefix):]
            if stripped:
                return stripped
    return page_name


def compute_display_name(page_info: dict) -> str:
    """Compute the filename stem (without .md) for this page."""
    page_name = page_info['name']
    parent_name = page_info.get('parent_page')
    if parent_name:
        page_name = strip_parent_prefix(page_name, parent_name)
    return sanitize_filename(page_name)


def compute_output_path(page_info: dict, vault_mode: str) -> str:
    """Compute relative output path for a page, nesting sub-pages in subdirectories."""
    section_path = page_info['section_path']
    parts = section_path.split('/')
    safe_parts = [sanitize_filename(p) for p in parts]

    if vault_mode == 'multi':
        safe_parts = safe_parts[1:]  # Remove notebook name (it becomes vault root)

    for ancestor_display in page_info.get('ancestor_display_names', page_info.get('ancestor_names', [])):
        safe_parts.append(sanitize_filename(ancestor_display))

    page_name = compute_display_name(page_info)
    return '/'.join(safe_parts + [page_name + '.md'])


def _enrich_display_names(all_pages: list[dict]):
    """Post-process pages to set display_name, parent_display_name, children_display_names."""
    name_to_idx: dict[str, int] = {}
    for idx, page in enumerate(all_pages):
        page['display_name'] = compute_display_name(page)
        name_to_idx.setdefault(page['name'], idx)

    for page in all_pages:
        if page.get('parent_page'):
            parent_idx = name_to_idx.get(page['parent_page'])
            if parent_idx is not None:
                page['parent_display_name'] = all_pages[parent_idx]['display_name']
            else:
                page['parent_display_name'] = sanitize_filename(page['parent_page'])

        if page.get('children'):
            children_display = []
            for child_name in page['children']:
                child_idx = name_to_idx.get(child_name)
                if child_idx is not None:
                    children_display.append(all_pages[child_idx]['display_name'])
                else:
                    children_display.append(sanitize_filename(child_name))
            page['children_display_names'] = children_display

        # Build ancestor display names for folder segments
        ancestor_display = []
        for ancestor_name in page.get('ancestor_names', []):
            ancestor_idx = name_to_idx.get(ancestor_name)
            if ancestor_idx is not None:
                ancestor_display.append(all_pages[ancestor_idx]['display_name'])
            else:
                ancestor_display.append(sanitize_filename(ancestor_name))
        page['ancestor_display_names'] = ancestor_display


# ============================================================================
# Language Detection
# ============================================================================

# German function words (articles, prepositions, conjunctions) that rarely appear in English
_GERMAN_MARKERS = {
    'der', 'die', 'das', 'ein', 'eine', 'einer', 'eines', 'einem', 'einen',
    'und', 'oder', 'aber', 'weil', 'wenn', 'dass', 'auch', 'nicht', 'noch',
    'ist', 'sind', 'wird', 'wurde', 'werden', 'hat', 'haben', 'hatte',
    'mit', 'von', 'auf', 'aus', 'bei', 'nach', 'für', 'über', 'unter',
    'durch', 'vor', 'zwischen', 'zum', 'zur', 'vom', 'beim', 'ins',
    'sich', 'wir', 'sie', 'ihr', 'sein', 'kann', 'muss', 'soll',
    'sehr', 'mehr', 'schon', 'dann', 'hier', 'dort', 'jetzt', 'immer',
    'wie', 'was', 'wer', 'wo', 'warum', 'welche', 'welcher',
    'diese', 'dieser', 'dieses', 'jede', 'jeder', 'alle', 'viele',
    'andere', 'neue', 'erste', 'zwei', 'drei',
}

# English function words that are less common in German
_ENGLISH_MARKERS = {
    'the', 'and', 'that', 'this', 'with', 'from', 'have', 'has', 'had',
    'not', 'but', 'are', 'was', 'were', 'been', 'being', 'will', 'would',
    'could', 'should', 'which', 'what', 'when', 'where', 'there', 'their',
    'they', 'them', 'than', 'then', 'also', 'only', 'each', 'every',
    'into', 'about', 'between', 'through', 'during', 'before', 'after',
    'above', 'below', 'because', 'while', 'however', 'although',
}


def _detect_language(text: str) -> str:
    """Detect whether text is primarily English, German, or mixed.

    Returns 'en', 'de', or 'mixed'. Uses function-word frequency heuristic.
    Requires at least 20 words for reliable detection.
    """
    words = re.findall(r'[a-züöäß]+', text.lower())
    if len(words) < 20:
        return 'en'  # default for very short pages

    de_count = sum(1 for w in words if w in _GERMAN_MARKERS)
    en_count = sum(1 for w in words if w in _ENGLISH_MARKERS)
    total = len(words)

    de_ratio = de_count / total
    en_ratio = en_count / total

    if de_ratio > 0.08 and en_ratio > 0.05:
        return 'mixed'
    elif de_ratio > 0.06:
        return 'de'
    else:
        return 'en'


# ============================================================================
# Auto-Wikilinks & AI Tags
# ============================================================================

def _split_frontmatter(markdown: str) -> tuple[str, str]:
    """Split markdown into (frontmatter + title heading, body).

    Returns everything up to and including the first H1 heading as 'frontmatter'
    so auto-wikify and entity linking don't touch the title.
    """
    if not markdown.startswith('---'):
        return '', markdown
    close = markdown.find('---', 3)
    if close == -1:
        return '', markdown
    end_idx = close + 3
    rest = markdown[end_idx:]
    # Also protect the first H1 heading (page title)
    title_match = re.match(r'(\s*# [^\n]*\n)', rest)
    if title_match:
        end_idx += title_match.end()
    return markdown[:end_idx], markdown[end_idx:]


_MAX_WIKIFY_LENGTH = 200_000  # Skip wikification for pages over 200KB to prevent regex DoS
_PROTECTED_PATTERN = re.compile(
    r'```[\s\S]*?```'          # fenced code blocks
    r'|`[^`\n]+`'             # inline code
    r'|\[\[[^\[\]]+\]\]'      # wikilinks (no nested brackets)
    r'|\[[^\]]*\]\([^)]*\)'   # markdown links
)

_GENERIC_PAGE_NAMES = {
    'research', 'other', 'general', 'todo', 'questions', 'summary',
    'notes', 'overview', 'introduction', 'discussion', 'results',
    'methods', 'background', 'conclusion', 'references', 'appendix',
    'agenda', 'minutes', 'action', 'update', 'status', 'plan',
    'clinical', 'data', 'analysis', 'review', 'report', 'template',
    'january', 'february', 'march', 'april', 'may', 'june',
    'july', 'august', 'september', 'october', 'november', 'december',
    'meetings', 'projects', 'tasks', 'inbox', 'archive', 'resources',
    'links', 'ideas', 'drafts', 'contacts', 'people', 'tools',
    'topics', 'issues', 'goals', 'priorities', 'decisions', 'feedback',
    'to meet', 'to do', 'to read', 'to review', 'to discuss',
}

_DOUBLE_BRACKET_RE = re.compile(r'\[\[\[\[([^\[\]]+)\]\]\]\]')


_PERSON_PREFIX_RE = re.compile(r'^.+[_] +(.+)')
_PARENTHETICAL_RE = re.compile(r'\s*\([^)]*\)\s*$')


def _build_page_name_aliases(all_page_names: set[str], current_page_name: str) -> dict[str, str]:
    """Build {search_text: link_target} for auto-wikification.

    Includes full page names and stripped person names (e.g., "Ralph Lindemann"
    extracted from "Onc_ Ralph Lindemann (IHC)").
    """
    aliases: dict[str, str] = {}

    for name in all_page_names:
        if name == current_page_name or len(name) <= 3:
            continue
        if name.lower() in _GENERIC_PAGE_NAMES:
            continue
        aliases[name] = name

        # Detect "Prefix_ Person Name" or "Prefix_ Person Name (note)" pattern
        m = _PERSON_PREFIX_RE.match(name)
        if m:
            person_name = m.group(1).strip()
            # Strip trailing parenthetical like "(IHC)" or "(ADC)"
            person_name = _PARENTHETICAL_RE.sub('', person_name).strip()
            # Only add if it looks like a full person name (2+ words, each capitalized)
            words = person_name.split()
            if (len(words) >= 2
                    and all(w[0].isupper() for w in words if w)
                    and person_name.lower() not in _GENERIC_PAGE_NAMES
                    and person_name not in aliases):
                aliases[person_name] = name

    return aliases


def _auto_wikify(markdown: str, all_page_names: set[str], current_page_name: str) -> str:
    """Replace mentions of other page names with [[wikilinks]] in body text."""
    frontmatter, body = _split_frontmatter(markdown)
    if not body.strip() or len(body) > _MAX_WIKIFY_LENGTH:
        return markdown

    # Build search text → link target mapping (includes person name aliases)
    aliases = _build_page_name_aliases(all_page_names, current_page_name)

    if not aliases:
        return markdown

    # Sort longest-first to avoid partial matches
    sorted_texts = sorted(aliases.keys(), key=len, reverse=True)

    # Split body into protected and unprotected segments
    segments = []
    last_end = 0
    for m in _PROTECTED_PATTERN.finditer(body):
        if m.start() > last_end:
            segments.append((body[last_end:m.start()], False))
        segments.append((m.group(), True))
        last_end = m.end()
    if last_end < len(body):
        segments.append((body[last_end:], False))

    # Replace in unprotected segments, marking results as protected
    for search_text in sorted_texts:
        link_target = aliases[search_text]
        pattern = re.compile(r'\b' + re.escape(search_text) + r'\b', re.IGNORECASE)
        new_segments = []
        for text, protected in segments:
            if protected:
                new_segments.append((text, True))
            else:
                parts = pattern.split(text)
                matches = pattern.findall(text)
                for i, part in enumerate(parts):
                    if part:
                        new_segments.append((part, False))
                    if i < len(matches):
                        if link_target != search_text:
                            link = f'[[{link_target}|{matches[i]}]]'
                        else:
                            link = f'[[{link_target}]]'
                        new_segments.append((link, True))
        segments = new_segments

    new_body = ''.join(text for text, _ in segments)
    new_body = _DOUBLE_BRACKET_RE.sub(r'[[\1]]', new_body)

    return frontmatter + new_body


def _inject_ai_tags(markdown: str, ai_tags: list[str]) -> str:
    """Merge AI-generated tags into the frontmatter tags: field."""
    if not ai_tags:
        return markdown

    frontmatter, body = _split_frontmatter(markdown)
    if not frontmatter:
        return markdown

    lines = frontmatter.split('\n')

    # Find existing tags section
    tags_start = None
    tags_end = None
    existing_tags = set()

    for i, line in enumerate(lines):
        if line.strip() == 'tags:':
            tags_start = i
        elif tags_start is not None and line.startswith('  - '):
            # Extract tag value: "  - "value"" or "  - value"
            tag_val = line.strip().removeprefix('- ').strip('"').strip("'")
            existing_tags.add(tag_val)
            tags_end = i
        elif tags_start is not None and not line.startswith('  - '):
            break

    # Deduplicate: only add tags not already present
    new_tags = [t for t in ai_tags if t not in existing_tags]
    if not new_tags:
        return markdown

    if tags_start is not None:
        # Insert after existing tags
        insert_pos = (tags_end + 1) if tags_end is not None else (tags_start + 1)
        for tag in reversed(new_tags):
            lines.insert(insert_pos, f'  - "{tag}"')
    else:
        # Insert tags: section before the closing ---
        closing_idx = len(lines) - 1
        while closing_idx > 0 and lines[closing_idx].strip() != '---':
            closing_idx -= 1
        # This branch runs only when no `tags:` section was found, so
        # existing_tags is always empty here — union is a no-op.
        tag_lines = ['tags:'] + [f'  - "{tag}"' for tag in sorted(new_tags)]
        for tl in reversed(tag_lines):
            lines.insert(closing_idx, tl)

    new_frontmatter = '\n'.join(lines)
    return new_frontmatter + body


_ENTITY_TYPES = ('genes', 'drugs', 'diseases', 'compounds', 'companies', 'roles',
                 'methods', 'clinical_trials', 'cell_lines', 'conferences', 'pathways',
                 'departments')


def _inject_entities(markdown: str, entities_dict: dict) -> str:
    """Inject extracted entities into YAML frontmatter."""
    if not entities_dict:
        return markdown

    frontmatter, body = _split_frontmatter(markdown)
    if not frontmatter:
        return markdown

    lines = frontmatter.split('\n')

    # Remove existing entities section if present
    entities_start = None
    entities_end = None
    for i, line in enumerate(lines):
        if line.strip() == 'entities:':
            entities_start = i
        elif entities_start is not None:
            # Blank lines or indented lines are part of the entities block
            if line.strip() == '' or line.startswith('  ') or line.startswith('\t'):
                entities_end = i
            else:
                break

    if entities_start is not None:
        end = (entities_end + 1) if entities_end is not None else (entities_start + 1)
        lines = lines[:entities_start] + lines[end:]

    # Insert entities before the closing ---
    closing_idx = len(lines) - 1
    while closing_idx > 0 and lines[closing_idx].strip() != '---':
        closing_idx -= 1

    entity_lines = ['entities:']
    for entity_type in _ENTITY_TYPES:
        items = entities_dict.get(entity_type, [])
        if items:
            entity_lines.append(f'  {entity_type}:')
            for item in sorted(set(items)):
                entity_lines.append(f'    - "{item}"')

    if len(entity_lines) > 1:
        for el in reversed(entity_lines):
            lines.insert(closing_idx, el)

    new_frontmatter = '\n'.join(lines)
    return new_frontmatter + body


def _wikify_entities(markdown: str, entities_dict: dict,
                     wikify_map: dict[str, str] | None = None,
                     current_page_name: str = '') -> str:
    """Convert extracted entities to [[wikilinks]] in body text.

    Args:
        markdown: Full markdown with frontmatter
        entities_dict: {type: [canonical_names]} for fallback
        wikify_map: {matched_text: canonical} from EntityResult.to_wikify_map().
                    When provided, links abbreviations (e.g. HNSCC) to their canonical page.
        current_page_name: Skip entities matching the current page to avoid self-links.
    """
    if not entities_dict and not wikify_map:
        return markdown

    frontmatter, body = _split_frontmatter(markdown)
    if not body.strip():
        return markdown

    # Build name→link_target mapping
    # wikify_map has both original text and canonical; entities_dict only has canonicals
    page_lower = current_page_name.lower() if current_page_name else ''
    entity_links: dict[str, str] = {}
    if wikify_map:
        for text, canonical in wikify_map.items():
            if len(text) > 2:
                if canonical.lower() == page_lower or text.lower() == page_lower:
                    continue
                entity_links[text] = canonical
    else:
        for entity_type in _ENTITY_TYPES:
            for name in entities_dict.get(entity_type, []):
                if len(name) > 2 and name.lower() != page_lower:
                    entity_links[name] = name

    if not entity_links:
        return markdown

    # Protect existing wikilinks, code blocks, inline code, markdown links
    segments = []
    last_end = 0
    for m in _PROTECTED_PATTERN.finditer(body):
        if m.start() > last_end:
            segments.append((body[last_end:m.start()], False))
        segments.append((m.group(), True))
        last_end = m.end()
    if last_end < len(body):
        segments.append((body[last_end:], False))

    # Replace entity mentions longest-first, marking results as protected
    sorted_texts = sorted(entity_links.keys(), key=len, reverse=True)
    for text_match in sorted_texts:
        link_target = entity_links[text_match]
        pattern = re.compile(r'\b' + re.escape(text_match) + r'\b', re.IGNORECASE)
        new_segments = []
        for text, protected in segments:
            if protected:
                new_segments.append((text, True))
            else:
                parts = pattern.split(text)
                matches = pattern.findall(text)
                for i, part in enumerate(parts):
                    if part:
                        new_segments.append((part, False))
                    if i < len(matches):
                        matched = matches[i]
                        if link_target != matched and link_target != text_match:
                            link = f'[[{link_target}|{matched}]]'
                        else:
                            link = f'[[{link_target}]]'
                        new_segments.append((link, True))
        segments = new_segments

    new_body = ''.join(text for text, _ in segments)
    new_body = _DOUBLE_BRACKET_RE.sub(r'[[\1]]', new_body)
    return frontmatter + new_body


# ============================================================================
# Sync Logic
# ============================================================================

_SKIP_PAGE_NAMES = {'Untitled', 'Untitled page', 'Neuer Abschnitt'}
# Mirror vision_ai/output.py::AI_NOTES_FOLDER and vision_ai/cache.py::CACHE_FILE
_AI_NOTES_FOLDER_NAME = '_ai_notes'
_VISION_CACHE_FILENAME = '.vision_ai_cache.json'
_AI_NOTES_CACHE_SUBPATH = f'{_AI_NOTES_FOLDER_NAME}/{_VISION_CACHE_FILENAME}'


def _att_folder_hash(att_dir: Path) -> str:
    """Fast metadata hash of an attachments folder (no file bytes read)."""
    with os.scandir(_win_safe_path(att_dir)) as it:
        entries = sorted(
            (e.name, int(st.st_mtime * 1000), st.st_size)
            for e in it if e.is_file()
            for st in (e.stat(),)
        )
    return hashlib.sha256(str(entries).encode()).hexdigest()[:16]


def _try_rmdir_parents(child: Path, stop_at: Path):
    """Walk up from child removing empty directories, stop at stop_at."""
    current = child
    while current != stop_at and current.parent != current:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _verify_migration_target(old_parent: Path, new_parent: Path) -> bool:
    """Return True if all files from old_parent exist at new_parent (safe to delete old)."""
    for subfolder in (ATTACHMENTS_FOLDER, _AI_NOTES_FOLDER_NAME):
        old_sub = old_parent / subfolder
        new_sub = new_parent / subfolder
        if not _path_exists_safe(old_sub):
            continue
        if not _path_exists_safe(new_sub):
            return False
        with os.scandir(_win_safe_path(old_sub)) as it:
            for e in it:
                if e.is_file() and not _path_exists_safe(new_sub / e.name):
                    return False
    return True


def determine_actions(state: dict, pages: list[dict], args) -> list[dict]:
    """Compare state against current pages, return list of sync actions."""
    actions = []
    current_keys = set()

    for page in pages:
        key = page_key(page['id'])
        current_keys.add(key)

        entry = state['pages'].get(key)

        if entry is None:
            if page['name'] in _SKIP_PAGE_NAMES:
                continue
            actions.append({'type': 'new', 'page': page, 'key': key})
            continue

        # Detect path change (e.g. flat → nested folder structure)
        new_rel_path = compute_output_path(page, args.vault_mode)
        if entry.get('active_file') and entry['active_file'] != new_rel_path:
            actions.append({'type': 'reexport', 'page': page, 'key': key, 'entry': entry,
                            'old_path': entry['active_file']})
            continue

        onenote_changed = (page['modified'] != entry.get('onenote_modified'))

        if not onenote_changed:
            needs_tags = (
                args.ai_tags
                and (args.ai_tags_force or key not in state.get('ai_entities', {}))
            )
            needs_vision = False
            if args.vision_ai and entry.get('active_file'):
                page_dir = Path(args.output_dir) / Path(entry['active_file']).parent
                att_dir = page_dir / ATTACHMENTS_FOLDER
                if os.path.isdir(_win_safe_path(att_dir)):
                    if args.vision_ai_force:
                        needs_vision = True
                    else:
                        att_hash = _att_folder_hash(att_dir)
                        stored = entry.get('vision_att_hash')
                        if stored is None:
                            # Backfill: if cache file already exists, page was processed before
                            if _path_exists_safe(page_dir / _AI_NOTES_CACHE_SUBPATH):
                                entry['vision_att_hash'] = att_hash
                                stored = att_hash
                        needs_vision = (stored != att_hash)
            # Obsidian file may have been deleted even though OneNote is unchanged
            if entry.get('active_file') and entry.get('status') != 'user_deleted':
                active_path = Path(args.output_dir) / entry['active_file']
                if not _path_exists_safe(active_path):
                    actions.append({'type': 'reexport', 'page': page, 'key': key, 'entry': entry})
                    continue
            if needs_tags or needs_vision:
                actions.append({'type': 'ai-enrich', 'page': page, 'key': key, 'entry': entry})
            continue

        # OneNote changed — check Obsidian side
        active_file = entry.get('active_file')
        if not active_file:
            actions.append({'type': 'reexport', 'page': page, 'key': key, 'entry': entry})
            continue
        active_path = Path(args.output_dir) / active_file

        if not _path_exists_safe(active_path):
            if args.force_reexport or entry.get('status') != 'user_deleted':
                actions.append({'type': 'reexport', 'page': page, 'key': key, 'entry': entry})
            continue

        current_hash = file_hash_if_modified(
            active_path, entry.get('content_hash', ''), entry.get('file_mtime'))
        obsidian_changed = (current_hash != entry.get('content_hash', ''))

        if not obsidian_changed:
            actions.append({'type': 'update', 'page': page, 'key': key, 'entry': entry})
        else:
            actions.append({'type': 'conflict', 'page': page, 'key': key, 'entry': entry})

    # Check for orphaned pages (in state but not in current OneNote)
    for key in state['pages']:
        if key not in current_keys:
            entry = state['pages'][key]
            if entry.get('status') != 'orphaned':
                actions.append({'type': 'orphan', 'key': key, 'entry': entry})

    # Auto-detect moves: when OneNote moves a page via cut+paste it assigns a new GUID,
    # making the old entry orphaned and the new one appear as "new". Match them by filename
    # stem (1:1 only — skip ambiguous cases where multiple pages share the same name).
    orphan_by_stem: dict[str, list] = {}
    for a in actions:
        if a['type'] == 'orphan':
            active_file = a['entry'].get('active_file', '')
            if active_file:
                stem = Path(active_file).stem
                orphan_by_stem.setdefault(stem, []).append(a)

    if orphan_by_stem:
        new_by_name: dict[str, list] = {}
        for a in actions:
            if a['type'] == 'new':
                display = a['page'].get('display_name', sanitize_filename(a['page']['name']))
                new_by_name.setdefault(display, []).append(a)

        move_orphan_keys: set[str] = set()
        move_new_keys: set[str] = set()
        move_actions = []

        for stem, o_list in orphan_by_stem.items():
            n_list = new_by_name.get(stem, [])
            if len(o_list) == 1 and len(n_list) == 1:
                o = o_list[0]
                n = n_list[0]
                # A name match alone is not evidence of a move: two notebooks can
                # each hold a page called "Owkin". Only pair pages that stay in
                # the same top-level folder (notebook); a cross-notebook page is
                # left as orphan + new, which keeps the old file and creates a
                # new one rather than relocating an unrelated note.
                old_top = Path(o['entry'].get('active_file', '')).parts[:1]
                new_top = Path(compute_output_path(n['page'], args.vault_mode)).parts[:1]
                if old_top != new_top:
                    continue
                move_actions.append({
                    'type': 'move',
                    'page': n['page'],
                    'key': n['key'],
                    'old_key': o['key'],
                    'old_path': o['entry'].get('active_file'),
                    'entry': o['entry'],
                })
                move_orphan_keys.add(o['key'])
                move_new_keys.add(n['key'])

        if move_actions:
            actions = [a for a in actions
                       if not (a['type'] == 'orphan' and a['key'] in move_orphan_keys)
                       and not (a['type'] == 'new' and a['key'] in move_new_keys)]
            actions.extend(move_actions)

    return actions


def print_dry_run(actions: list[dict], state: dict, args=None):
    """Print summary of what would happen."""
    by_type = {}
    for action in actions:
        by_type.setdefault(action['type'], []).append(action)

    print('\n' + '=' * 60)
    print('OneNote -> Obsidian Sync (DRY RUN)')
    print('=' * 60)
    if state.get('last_sync'):
        print(f'Last sync: {state["last_sync"]}')
    print()

    orphan_action = getattr(args, 'orphan_action', 'keep') if args else 'keep'
    orphan_labels = {
        'keep':   ('ORPHANED (deleted from OneNote — file kept on disk)', '[O]'),
        'drop':   ('ORPHANED — drop from tracking, vault file kept', '[O]'),
        'delete': ('ORPHANED — vault file will be deleted', '[O]'),
    }
    type_labels = {
        'new': ('NEW', '[N]'),
        'update': ('UPDATE (OneNote changed)', '[U]'),
        'conflict': ('CONFLICT (both changed)', '[C]'),
        'reexport': ('RE-EXPORT', '[R]'),
        'orphan': orphan_labels[orphan_action],
        'move': ('MOVE (same name, new OneNote ID — file will be relocated)', '[M]'),
        'keep_obsidian': ('KEEP OBSIDIAN (update state only)', '[K]'),
        'ai-enrich': ('AI PROCESSING (tags/vision pending)', '[A]'),
    }

    total_skip = max(
        0,
        len(state.get('pages', {})) - sum(
            len(v) for k, v in by_type.items() if k != 'new'
        ),
    )

    for action_type, (label, marker) in type_labels.items():
        items = by_type.get(action_type, [])
        if items:
            safe_print(f'{label}: {len(items)} pages')
            for item in items[:10]:
                page = item.get('page', {})
                entry = item.get('entry', {})
                if action_type == 'move':
                    old = item.get('old_path', '?')
                    new_path = page.get('section_path', '') + '/' + page.get('name', '?')
                    safe_print(f'  {marker} {old}  ->  {new_path}')
                else:
                    path = page.get('section_path', entry.get('onenote_path', ''))
                    name = page.get('name', entry.get('page_name', '?'))
                    safe_print(f'  {marker} {path}/{name}')
            if len(items) > 10:
                safe_print(f'  ... ({len(items) - 10} more)')
            print()

    if total_skip > 0:
        print(f'SKIPPED (unchanged): {total_skip} pages')
    print(f'\nSummary: {len(actions)} actions pending')


def execute_actions(actions: list[dict], state: dict, args, temp_dir: Path,
                    page_id_map: dict | None = None, all_page_names: set[str] | None = None):
    """Execute sync actions: export pages, write files, update state."""
    if not actions:
        print('  Nothing to sync — all pages up to date.')
        return

    # Track used file paths to handle duplicates
    used_paths = set()

    # Collect page IDs that need content export ('move' reuses the existing file, no export needed)
    pages_to_export = [
        a['page'] for a in actions if a['type'] in ('new', 'update', 'conflict', 'reexport')
    ]
    pages_to_enrich = [a for a in actions if a['type'] == 'ai-enrich']

    if pages_to_enrich:
        print(f'\n  AI processing {len(pages_to_enrich)} page(s) from disk...')

    if pages_to_export:
        print(f'\n  Fetching {len(pages_to_export)} page(s) from OneNote...')
        page_ids = [p['id'] for p in pages_to_export]
        publish_ink = args.vision_ai and not args.dry_run
        errors, ink_count = run_powershell_export(temp_dir, page_ids, publish_ink=publish_ink)
        if errors:
            print(f'  Warnings: {len(errors)} page(s) had export errors.')
            for err in errors[:5]:
                print(f'    {err[:100]}')
        if ink_count:
            if publish_ink:
                safe_print(f'  Published {ink_count} ink page(s) as PDF for transcription.')
            else:
                safe_print(f'  Found {ink_count} page(s) with handwritten ink.'
                           ' Re-run with --vision-ai to transcribe.')

    # Process each action
    for i, action in enumerate(actions):
        atype = action['type']
        key = action['key']
        page = action.get('page', {})

        if atype == 'orphan':
            entry = action['entry']
            orphan_action = getattr(args, 'orphan_action', 'keep')
            page_name = entry.get('page_name', '?')
            if orphan_action == 'drop':
                state['pages'].pop(key, None)
                print(f'  [O] Dropped from tracking: {page_name}')
            elif orphan_action == 'delete':
                active_file = entry.get('active_file')
                if active_file:
                    file_path = Path(args.output_dir) / active_file
                    if _path_exists_safe(file_path):
                        os.remove(_win_safe_path(file_path))
                        print(f'  [O] Deleted: {page_name}')
                    else:
                        print(f'  [O] Already gone: {page_name}')
                state['pages'].pop(key, None)
            else:  # keep (default)
                entry['status'] = 'orphaned'
                print(f'  [O] Orphaned: {page_name}')
            continue

        if atype == 'ai-enrich':
            entry = action['entry']
            enrich_path = Path(args.output_dir) / entry['active_file']
            _handle_enrich(action, state, args, enrich_path)
            safe_print(f'\r  [A] {i+1}/{len(actions)} {page.get("name", "")[:50]:<50}',
                       end='', flush=True)
            continue

        # Compute output path
        rel_path = compute_output_path(page, args.vault_mode)

        if args.vault_mode == 'multi':
            nb_name = sanitize_filename(page['section_path'].split('/')[0])
            out_dir = Path(args.output_dir) / nb_name
        else:
            out_dir = Path(args.output_dir)

        full_path = out_dir / rel_path

        # Handle duplicate filenames
        if rel_path in used_paths:
            base = rel_path.rsplit('.md', 1)[0]
            counter = 2
            while f'{base} ({counter}).md' in used_paths:
                counter += 1
            rel_path = f'{base} ({counter}).md'
            full_path = out_dir / rel_path
        used_paths.add(rel_path)

        if atype == 'keep_obsidian':
            _handle_keep_obsidian(action, state, args, full_path, rel_path)
        elif atype == 'move':
            _handle_move(action, state, args, full_path, out_dir, rel_path)
        elif atype == 'conflict':
            _handle_conflict(action, state, args, temp_dir, full_path, out_dir, rel_path,
                             page_id_map, all_page_names)
        elif atype in ('new', 'update', 'reexport'):
            _handle_export(action, state, args, temp_dir, full_path, out_dir, rel_path,
                           page_id_map, all_page_names)

        # Remove the orphan file when a section move produced a new export path.
        old_path_rel = action.get('old_path')
        if old_path_rel and old_path_rel != rel_path and _path_exists_safe(full_path):
            old_full = out_dir / old_path_rel
            old_parent = old_full.parent
            new_parent = full_path.parent

            if _win_safe_path(old_parent) != _win_safe_path(new_parent):
                # Phase 1: Copy attachments/ai_notes to new location
                for subfolder in (ATTACHMENTS_FOLDER, _AI_NOTES_FOLDER_NAME):
                    old_sub = old_parent / subfolder
                    new_sub = new_parent / subfolder
                    if not _path_exists_safe(old_sub):
                        continue
                    _mkdir_safe(new_sub, exist_ok=True)
                    with os.scandir(_win_safe_path(old_sub)) as it:
                        for e in it:
                            dst = new_sub / e.name
                            if not _path_exists_safe(dst):
                                shutil.copy2(
                                    _win_safe_path(old_sub / e.name),
                                    _win_safe_path(dst))

                # Phase 2: Verify all old content exists at new location
                if _verify_migration_target(old_parent, new_parent):
                    # Safe to remove old files
                    if _path_exists_safe(old_full):
                        os.remove(_win_safe_path(old_full))
                    for subfolder in (ATTACHMENTS_FOLDER, _AI_NOTES_FOLDER_NAME):
                        old_sub = old_parent / subfolder
                        if _path_exists_safe(old_sub):
                            try:
                                shutil.rmtree(_win_safe_path(old_sub))
                            except OSError:
                                pass
                    _try_rmdir_parents(old_parent, out_dir)
                    safe_print(f'\n  [M] Migrated: {old_path_rel} -> {rel_path}')
                else:
                    # Verification failed — keep old files, log warning
                    if _path_exists_safe(old_full):
                        os.remove(_win_safe_path(old_full))
                    safe_print(f'\n  [!] Partial migrate: {old_path_rel} -> {rel_path}'
                               f' (old attachments kept — verify manually)')
            else:
                # Same parent dir, just remove old .md
                if _path_exists_safe(old_full):
                    os.remove(_win_safe_path(old_full))
                safe_print(f'\n  [M] Migrated: {old_path_rel} -> {rel_path}')

        safe_print(f'\r  [{atype[0].upper()}] {i+1}/{len(actions)} {page.get("name", "")[:50]:<50}',
                   end='', flush=True)

    print()


def _handle_keep_obsidian(action, state, args, full_path, rel_path):
    """Keep the Obsidian file as-is but update sync state to match it."""
    page = action['page']
    key = action['key']

    state['pages'][key] = {
        'onenote_id': page['id'],
        'onenote_path': page['section_path'],
        'page_name': page['name'],
        'onenote_modified': page['modified'],
        'active_file': rel_path,
        'content_hash': file_hash(full_path) if _path_exists_safe(full_path) else '',
        'status': 'synced',
    }
    if action.get('entry', {}).get('vision_att_hash'):
        state['pages'][key]['vision_att_hash'] = action['entry']['vision_att_hash']


_VALID_DOMAINS: frozenset[str] = frozenset()
_DOMAIN_ALIASES: dict[str, str] = {}


def _init_taxonomy(vault_root: Path) -> None:
    """Load canonical domain vocabulary from ``<vault>/_taxonomy.json``.

    The vault is the single source of truth (written by 2nd-brain's
    audit_frontmatter reconciler from vault_core/domains.py). No fallback:
    if the file is missing or malformed, domain inference is disabled and
    frontmatter is written without a domain field.
    """
    global _VALID_DOMAINS, _DOMAIN_ALIASES
    manifest_path = Path(vault_root) / '_taxonomy.json'
    if not manifest_path.exists():
        safe_print(f'  [taxonomy] {manifest_path.name} not found in vault; '
                   f'domain inference disabled for this run.')
        return
    try:
        data = json.loads(manifest_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            safe_print(f'  [taxonomy] unexpected schema in {manifest_path.name} '
                       f'(root is {type(data).__name__}, expected object); '
                       f'domain inference disabled.')
            return
        _VALID_DOMAINS = frozenset(data.get('valid_domains') or [])
        _DOMAIN_ALIASES = dict(data.get('domain_aliases') or {})
    except (OSError, json.JSONDecodeError, TypeError, AttributeError) as e:
        safe_print(f'  [taxonomy] failed to load {manifest_path.name}: {e}; '
                   f'domain inference disabled.')


def _canonical_domain(raw: str) -> str:
    """Normalize a proposed domain to canonical; '' if not resolvable."""
    if not raw or not _VALID_DOMAINS:
        return ''
    key = raw.strip().lower()
    if key in _VALID_DOMAINS:
        return key
    return _DOMAIN_ALIASES.get(key, '')


def _infer_type_and_domain(notebook: str, section: str, tags: list[str],
                           entities: dict) -> tuple[str, str]:
    """Infer note type and domain from metadata.

    Returns (type_value, domain_value). Either may be empty string if not confidently determined.
    """
    nb_lower = notebook.lower() if notebook else ''
    sec_lower = section.lower() if section else ''
    tags_set = set(t.lower() for t in tags) if tags else set()

    # --- Type inference ---
    note_type = 'knowledge'

    if 'meeting' in nb_lower or 'meeting' in sec_lower:
        note_type = 'meeting'
    elif nb_lower == 'projects' or nb_lower == 'project_lead':
        note_type = 'project-note'
    elif nb_lower == 'conferences':
        note_type = 'knowledge'
    elif nb_lower == 'x-omics snippets':
        note_type = 'knowledge'
    elif nb_lower == 'concepts':
        note_type = 'knowledge'
    elif nb_lower == 'assignment':
        note_type = 'project-note'

    # --- Domain inference ---
    # Priority: explicit tag signals > entity signals > notebook/section signals
    domain = ''

    # Tag-based signals (strongest)
    adc_tags = {'adc-development', 'antibody-drug-conjugates', 'adc-design',
                'adc-optimization', 'adc-payloads', 'adc-targets', 'adc-therapy'}
    onco_tags = {'immuno-oncology', 'immunotherapy', 'checkpoint-inhibitors',
                 'tumor-microenvironment', 'car-t', 'immune-evasion', 'oncology'}
    comp_bio_tags = {'computational-oncology', 'bioinformatics-pipeline', 'scrna-seq',
                     'single-cell-genomics', 'bulk-rna-seq', 'computational-biology',
                     'genomics', 'transcriptomics', 'wes', 'variant-calling'}
    ai_tags = {'machine-learning', 'deep-learning', 'artificial-intelligence',
               'neural-networks', 'ai-tools', 'ai-applications'}
    drug_disc_tags = {'drug-discovery', 'target-identification', 'virtual-screening',
                      'small-molecule', 'hit-identification', 'lead-optimization'}

    if tags_set & adc_tags:
        domain = 'adc'
    elif tags_set & comp_bio_tags:
        domain = 'computational-biology'
    elif tags_set & ai_tags:
        domain = 'ai-ml'
    elif tags_set & drug_disc_tags:
        domain = 'drug-discovery'
    elif tags_set & onco_tags:
        domain = 'tumor-immunology'

    # Entity-based fallback
    if not domain:
        methods = set(m.lower() for m in entities.get('methods', []))
        adc_methods = {'adc', 'bispecific antibody', 'monoclonal antibody'}
        comp_methods = {'scrna-seq', 'bulk rna-seq', 'spatial transcriptomics',
                        'deconvolution', 'clustering', 'differential expression'}
        ai_methods = {'deep learning', 'machine learning', 'neural network'}

        if methods & adc_methods:
            domain = 'adc'
        elif methods & comp_methods:
            domain = 'computational-biology'
        elif methods & ai_methods:
            domain = 'ai-ml'

    # Section-based fallback
    if not domain:
        if 'adc' in sec_lower or 'ic adc' in sec_lower:
            domain = 'adc'
        elif 'omics' in nb_lower or 'pipeline' in sec_lower or 'bioinformatics' in sec_lower:
            domain = 'computational-biology'
        elif 'conference' in nb_lower:
            domain = 'oncology'

    # Final canonicalization via shared taxonomy (drops any drift that slipped through).
    if domain:
        canon = _canonical_domain(domain)
        if canon:
            domain = canon

    return note_type, domain


def _inject_type_domain(markdown: str, note_type: str, domain: str) -> str:
    """Inject type and domain fields into existing YAML frontmatter."""
    m = re.match(r'^---\n(.*?\n)---', markdown, re.DOTALL)
    if not m:
        return markdown

    fm_text = m.group(1)
    rest = markdown[m.end():]

    # Don't overwrite if already present
    has_type = '\ntype:' in fm_text or fm_text.startswith('type:')
    has_domain = '\ndomain:' in fm_text or fm_text.startswith('domain:')

    if has_type and has_domain:
        return markdown

    insert_lines = []
    if not has_type and note_type:
        insert_lines.append(f'type: {note_type}')
    if not has_domain and domain:
        insert_lines.append(f'domain: {domain}')

    if not insert_lines:
        return markdown

    # Insert after title line (first field)
    lines = fm_text.split('\n')
    # Find insertion point: after title or author line
    insert_idx = 1
    for i, line in enumerate(lines):
        if line.startswith('title:') or line.startswith('author:'):
            insert_idx = i + 1
            # Skip multi-line values (contributors list etc.)
            while insert_idx < len(lines) and lines[insert_idx].startswith('  '):
                insert_idx += 1
            break

    for j, il in enumerate(insert_lines):
        lines.insert(insert_idx + j, il)

    return '---\n' + '\n'.join(lines) + '---' + rest


def _apply_ai_processing(markdown: str, page_name: str, section_path: str,
                         key: str, state: dict, args) -> str:
    """Run AI tags and/or entity extraction on markdown. Returns enriched markdown.

    Updates state['ai_entities'] and state['ai_tags'] caches.
    Raises on failure (caller decides how to handle).
    """
    run_entities = not args.no_entities

    if args.ai_tags and run_entities:
        from entities.llm_extractor import extract_tags_and_entities
        from entities.extractor import extract_entities, EntityResult, EntityMention
        from entities.dictionaries import load_dictionaries
        from vision_ai.tagger import _strip_frontmatter, _content_hash, MIN_WORD_COUNT

        body = _strip_frontmatter(markdown)
        content_hash = _content_hash(body)

        if 'ai_entities' not in state:
            state['ai_entities'] = {}
        cached = state['ai_entities'].get(key)
        force = args.ai_tags_force or args.entities_force

        wikify_map = None
        if cached and not force and cached.get('hash') == content_hash:
            ai_tags = cached.get('tags', [])
            entities_dict = cached.get('entities', {})
            wikify_map = cached.get('wikify_map')
        else:
            word_count = len(body.split())
            if word_count >= MIN_WORD_COUNT:
                dicts = load_dictionaries()
                tier1_result = extract_entities(body, dicts)

                ai_tags, llm_entities = extract_tags_and_entities(
                    body, page_name, section_path)

                tier2_result = EntityResult()
                for plural in _ENTITY_TYPES:
                    singular = plural.rstrip('s')
                    if singular.endswith('ie'):
                        singular = singular[:-2] + 'y'
                    for name in llm_entities.get(plural, []):
                        getattr(tier2_result, plural).append(EntityMention(
                            text=name, canonical=name, entity_type=singular))

                tier1_result.merge(tier2_result)
                entities_dict = tier1_result.to_dict()
                wikify_map = tier1_result.to_wikify_map()
            else:
                ai_tags = []
                entities_dict = {}
                wikify_map = None

            state['ai_entities'][key] = {
                'hash': content_hash,
                'tags': ai_tags,
                'entities': entities_dict,
                'wikify_map': wikify_map,
            }
            if 'ai_tags' not in state:
                state['ai_tags'] = {}
            state['ai_tags'][key] = {'hash': content_hash, 'tags': ai_tags}

        if ai_tags:
            markdown = _inject_ai_tags(markdown, ai_tags)
        if entities_dict:
            markdown = _wikify_entities(markdown, entities_dict, wikify_map, page_name)
            if args.dataview:
                markdown = _inject_entities(markdown, entities_dict)

    elif args.ai_tags:
        from vision_ai.tagger import generate_tags
        ai_tags = generate_tags(
            markdown_body=markdown,
            page_title=page_name,
            section_path=section_path,
            existing_tags=[],
            state=state,
            page_key=key,
            force=args.ai_tags_force,
        )
        if ai_tags:
            markdown = _inject_ai_tags(markdown, ai_tags)

    elif run_entities:
        from entities.extractor import extract_entities
        from entities.dictionaries import load_dictionaries
        from vision_ai.tagger import _strip_frontmatter, _content_hash, MIN_WORD_COUNT

        body = _strip_frontmatter(markdown)
        content_hash = _content_hash(body)

        if 'ai_entities' not in state:
            state['ai_entities'] = {}
        cached = state['ai_entities'].get(key)

        if cached and not args.entities_force and cached.get('hash') == content_hash:
            entities_dict = cached.get('entities', {})
            wikify_map = cached.get('wikify_map')
        else:
            word_count = len(body.split())
            if word_count >= MIN_WORD_COUNT:
                dicts = load_dictionaries()
                result = extract_entities(body, dicts)
                entities_dict = result.to_dict()
                wikify_map = result.to_wikify_map()
            else:
                entities_dict = {}
                wikify_map = None
            state['ai_entities'][key] = {
                'hash': content_hash,
                'entities': entities_dict,
                'wikify_map': wikify_map,
            }

        if entities_dict:
            markdown = _wikify_entities(markdown, entities_dict, wikify_map, page_name)
            if args.dataview:
                markdown = _inject_entities(markdown, entities_dict)

    # Infer and inject type + domain from all available signals
    if args.dataview:
        import yaml as _yaml
        _fm_match = re.match(r'^---\n(.*?\n)---', markdown, re.DOTALL)
        if _fm_match:
            try:
                _fm_data = _yaml.safe_load(_fm_match.group(1)) or {}
            except Exception:
                _fm_data = {}
            _notebook = _fm_data.get('notebook', '')
            _section = _fm_data.get('section', '')
            _tags = _fm_data.get('tags', [])
            _entities = _fm_data.get('entities', {}) or {}
            _note_type, _domain = _infer_type_and_domain(_notebook, _section, _tags, _entities)
            if _note_type or _domain:
                markdown = _inject_type_domain(markdown, _note_type, _domain)

    return markdown


def _handle_enrich(action, state, args, full_path):
    """Apply AI tags/entities/vision to an already-exported page (reads from disk, no COM needed)."""
    page = action['page']
    key = action['key']

    if not _path_exists_safe(full_path):
        return

    markdown = _read_text_safe(full_path)
    changed = False

    # AI tags + entity extraction
    if args.ai_tags or not args.no_entities:
        try:
            enriched = _apply_ai_processing(
                markdown, page['name'], page.get('section_path', ''),
                key, state, args)
            if enriched != markdown:
                markdown = enriched
                changed = True
        except ImportError as e:
            safe_print(f'\n  [!] AI dependencies not available: {e}')
        except Exception as e:
            safe_print(f'\n  [!] AI tagging failed for {page["name"]}: {e}')

    # Vision AI analysis of on-disk attachments
    if args.vision_ai:
        att_dir = full_path.parent / ATTACHMENTS_FOLDER
        if os.path.isdir(_win_safe_path(att_dir)):
            embed_order = _parse_embed_order(markdown)
            referenced = {e['filename'] for e in embed_order if e['type'] in ('image', 'file')}
            with os.scandir(_win_safe_path(att_dir)) as scan:
                image_files = [att_dir / e.name for e in scan
                               if e.is_file()
                               and Path(e.name).suffix.lower() in ('.png', '.jpg', '.jpeg',
                                                                    '.gif', '.bmp', '.pdf',
                                                                    '.docx', '.pptx', '.xlsx',
                                                                    '.csv')
                               and e.name in referenced]
            if image_files:
                try:
                    from vision_ai import analyze_page_attachments
                    images = {f.name: _read_bytes_safe(f) for f in image_files}
                    page_context = {
                        'page_name': page['name'],
                        'section_path': page.get('section_path', ''),
                        'markdown_text': markdown,
                        'parent_page': page.get('parent_page'),
                        'embed_order': embed_order,
                    }
                    analyze_page_attachments(
                        page_md_path=full_path,
                        attachments_dir=att_dir,
                        images=images,
                        page_context=page_context,
                        force=args.vision_ai_force,
                    )
                except ImportError as e:
                    safe_print(f'\n  [!] Vision AI dependencies not installed: {e}')
                except Exception as e:
                    safe_print(f'\n  [!] Vision AI failed for {page["name"]}: {e}')

    if changed:
        _write_text_safe(full_path, markdown)
        _retire_colliding_entity_stub(full_path, args.output_dir)
    # Update state hash (vision AI may have modified the file via callout injection)
    if changed or args.vision_ai:
        state['pages'][key]['content_hash'] = file_hash(full_path)
        state['pages'][key]['file_mtime'] = os.stat(_win_safe_path(full_path)).st_mtime
    if args.vision_ai:
        att_dir = full_path.parent / ATTACHMENTS_FOLDER
        if os.path.isdir(_win_safe_path(att_dir)):
            # Store even when image_files was empty: prevents re-entry for folders with
            # no processable attachments on the next incremental run.
            state['pages'][key]['vision_att_hash'] = _att_folder_hash(att_dir)


def _parse_embed_order(markdown: str) -> list[dict]:
    """Parse the embed order from generated markdown for Vision AI context."""
    embed_order = []
    current_text = []
    lines = markdown.split('\n')

    # Skip YAML frontmatter block if present
    start = 0
    if lines and lines[0].strip() == '---':
        for i in range(1, len(lines)):
            if lines[i].strip() == '---':
                start = i + 1
                break

    for line in lines[start:]:
        stripped = line.strip()
        # Match ![[_attachments/filename]] or [[_attachments/filename]] (anywhere on line)
        embed_match = re.search(r'(!?\[\[_attachments/(.+?)\]\])', stripped)
        if embed_match:
            if current_text:
                text = '\n'.join(current_text).strip()
                if text:
                    embed_order.append({'type': 'text', 'filename': '', 'text': text})
                current_text = []
            filename = embed_match.group(2)
            embed_order.append({'type': 'image' if embed_match.group(1).startswith('!') else 'file',
                                'filename': filename, 'text': ''})
        elif stripped.startswith('#'):
            if current_text:
                text = '\n'.join(current_text).strip()
                if text:
                    embed_order.append({'type': 'text', 'filename': '', 'text': text})
                current_text = []
            embed_order.append({'type': 'text', 'filename': '', 'text': stripped})
        elif stripped:
            current_text.append(stripped)

    if current_text:
        text = '\n'.join(current_text).strip()
        if text:
            embed_order.append({'type': 'text', 'filename': '', 'text': text})

    return embed_order


_INK_SECTION_HEADER = '## Handwritten Notes'


def _transcribe_ink_via_vision(pdf_path: Path, page_name: str, section_path: str) -> str | None:
    """Use Claude Vision to transcribe handwritten content from a rendered page PDF."""
    from vision_ai.vision_utils import pdf_to_images, encode_image, build_vision_message
    from vision_ai.client import api_call_with_retry, get_vision_model

    pdf_bytes = _read_bytes_safe(pdf_path)
    try:
        pil_images = pdf_to_images(pdf_bytes, dpi=200, max_pages=3)
    except Exception as e:
        safe_print(f'\n  [!] Ink PDF rendering failed for {page_name}: {e}', file=sys.stderr)
        return None
    if not pil_images:
        return None

    encoded = [encode_image(img, max_dim=2048) for img in pil_images]

    prompt = (
        f"Page: {page_name}\nSection: {section_path}\n\n"
        "This is a rendered OneNote page containing handwritten text. "
        "Transcribe ALL handwritten text you can see, preserving paragraph structure. "
        "For scientific terms, gene names, protein names, chemical formulas, or "
        "abbreviations, be precise. Output the transcribed text as clean markdown. "
        "Do not add commentary or preamble. "
        "If there is typed text mixed with handwriting, only transcribe the "
        "handwritten portions."
    )

    messages = build_vision_message(encoded, prompt)
    try:
        response = api_call_with_retry(messages, max_tokens=4096, model=get_vision_model())
        return response.strip() if response else None
    except Exception as e:
        safe_print(f'\n  [!] Ink vision transcription failed for {page_name}: {e}', file=sys.stderr)
        return None


def _replace_ink_section(markdown: str, vision_text: str) -> str:
    """Replace the fallback recognizedText section with Vision AI transcription."""
    idx = markdown.find(_INK_SECTION_HEADER)
    if idx == -1:
        return markdown.rstrip() + '\n\n---\n\n' + _INK_SECTION_HEADER + '\n\n' + vision_text + '\n'

    # Find the content separator before the ink header (skip past YAML frontmatter close)
    yaml_close = markdown.find('\n---', 3)
    content_sep = markdown.rfind('\n---\n', yaml_close + 1, idx)
    cut = content_sep + 1 if content_sep != -1 else idx

    return markdown[:cut] + '---\n\n' + _INK_SECTION_HEADER + '\n\n' + vision_text + '\n'


def _handle_export(action, state, args, temp_dir, full_path, out_dir, rel_path,
                   page_id_map=None, all_page_names=None):
    """Export or update a page."""
    page = action['page']
    key = action['key']

    xml_path = temp_dir / f'{page_key(page["id"])}.xml'
    if not xml_path.exists():
        return

    markdown, images, has_ink = convert_page_xml(xml_path, page, args.skip_images, page_id_map)

    # Skip empty pages with generic names (OneNote placeholders)
    if page['name'] in _SKIP_PAGE_NAMES:
        _, body = _split_frontmatter(markdown)
        body_stripped = body.strip()
        if not body_stripped or len(body_stripped) < 20:
            return

    # AI semantic tags + entity extraction
    if (args.ai_tags or not args.no_entities) and not args.dry_run:
        try:
            markdown = _apply_ai_processing(
                markdown, page['name'], page.get('section_path', ''),
                key, state, args)
        except ImportError as e:
            print(f'\n  [!] Entity/tag dependencies not available: {e}')
        except Exception as e:
            print(f'\n  [!] Entity extraction/tagging failed for {page["name"]}: {e}')

    # Ink Vision AI transcription (replaces OneNote recognizedText with better result)
    if has_ink and args.vision_ai and not args.dry_run:
        ink_pdf_path = temp_dir / f'{page_key(page["id"])}_ink.pdf'
        if ink_pdf_path.exists():
            if 'ink_vision' not in state:
                state['ink_vision'] = {}
            ink_pdf_hash = file_hash(ink_pdf_path)
            cached_ink = state['ink_vision'].get(key)

            if cached_ink and not args.vision_ai_force and cached_ink.get('hash') == ink_pdf_hash:
                ink_vision_text = cached_ink.get('text') or None
            else:
                ink_vision_text = _transcribe_ink_via_vision(
                    ink_pdf_path, page['name'], page.get('section_path', ''))
                state['ink_vision'][key] = {
                    'hash': ink_pdf_hash,
                    'text': ink_vision_text or '',
                }

            if ink_vision_text:
                markdown = _replace_ink_section(markdown, ink_vision_text)
        else:
            safe_print(f'\n  [!] Ink PDF not found for "{page["name"]}" — transcription skipped.',
                       file=sys.stderr)

    # Auto-wikilinks
    if all_page_names:
        markdown = _auto_wikify(markdown, all_page_names, page.get('display_name', page['name']))

    # Language detection — inject into frontmatter
    _, body_part = _split_frontmatter(markdown)
    if body_part.strip():
        lang = _detect_language(body_part)
        # Insert before the closing --- of the YAML block
        yaml_close = markdown.find('\n---', 4)
        if yaml_close != -1:
            markdown = markdown[:yaml_close] + f'\nlanguage: {lang}' + markdown[yaml_close:]

    # Write markdown file
    _mkdir_safe(full_path.parent, exist_ok=True)
    _write_text_safe(full_path, markdown)
    _retire_colliding_entity_stub(full_path, args.output_dir)

    # Write images
    if images:
        att_dir = full_path.parent / ATTACHMENTS_FOLDER
        _mkdir_safe(att_dir, exist_ok=True)
        for img_name, img_data in images.items():
            _write_bytes_safe(att_dir / img_name, img_data)

    # Vision AI post-processing
    if args.vision_ai and images and not args.dry_run:
        try:
            from vision_ai import analyze_page_attachments
        except ImportError as e:
            print(f'\n  [!] Vision AI dependencies not installed: {e}')
            print('      Install with: pip install anthropic pymupdf pdfplumber python-pptx pandas tabulate')
        else:
            try:
                embed_order = _parse_embed_order(markdown)
                page_context = {
                    'page_name': page['name'],
                    'section_path': page.get('section_path', ''),
                    'markdown_text': markdown,
                    'parent_page': page.get('parent_page'),
                    'embed_order': embed_order,
                }
                analyze_page_attachments(
                    page_md_path=full_path,
                    attachments_dir=full_path.parent / ATTACHMENTS_FOLDER,
                    images=images,
                    page_context=page_context,
                    force=args.vision_ai_force,
                )
            except Exception as e:
                print(f'\n  [!] Vision AI failed for {page["name"]}: {e}')

    # Update state
    state['pages'][key] = {
        'onenote_id': page['id'],
        'onenote_path': page['section_path'],
        'page_name': page['name'],
        'onenote_modified': page['modified'],
        'active_file': rel_path,
        'content_hash': file_hash(full_path),
        'file_mtime': os.stat(_win_safe_path(full_path)).st_mtime if _path_exists_safe(full_path) else None,
        'status': 'synced',
    }
    if args.vision_ai and not args.dry_run:
        att_dir = full_path.parent / ATTACHMENTS_FOLDER
        if os.path.isdir(_win_safe_path(att_dir)):
            state['pages'][key]['vision_att_hash'] = _att_folder_hash(att_dir)


def _handle_move(action, state, args, full_path, out_dir, rel_path):
    """Move an existing Obsidian file to a new path when OneNote moved the page (new GUID, same name)."""
    page = action['page']
    key = action['key']
    old_key = action['old_key']
    old_path_rel = action['old_path']

    if not old_path_rel:
        return

    old_full = out_dir / old_path_rel
    if not _path_exists_safe(old_full):
        return

    _mkdir_safe(full_path.parent, exist_ok=True)
    shutil.move(_win_safe_path(old_full), _win_safe_path(full_path))

    # Move or merge the _attachments folder
    old_att = old_full.parent / ATTACHMENTS_FOLDER
    new_att = full_path.parent / ATTACHMENTS_FOLDER
    if _path_exists_safe(old_att) and _win_safe_path(old_att) != _win_safe_path(new_att):
        if _path_exists_safe(new_att):
            with os.scandir(_win_safe_path(old_att)) as it:
                for e in it:
                    src = old_att / e.name
                    dst = new_att / e.name
                    if not _path_exists_safe(dst):
                        shutil.move(_win_safe_path(src), _win_safe_path(dst))
            try:
                old_att.rmdir()
            except OSError:
                pass
        else:
            shutil.move(_win_safe_path(old_att), _win_safe_path(new_att))

    # Remove now-empty old section directory
    try:
        old_full.parent.rmdir()
    except OSError:
        pass

    # Drop old state entry, register new page at new path
    state['pages'].pop(old_key, None)
    state['pages'][key] = {
        'onenote_id': page['id'],
        'onenote_path': page['section_path'],
        'page_name': page['name'],
        'onenote_modified': page['modified'],
        'active_file': rel_path,
        'content_hash': file_hash(full_path) if _path_exists_safe(full_path) else '',
        'file_mtime': os.stat(_win_safe_path(full_path)).st_mtime if _path_exists_safe(full_path) else None,
        'status': 'synced',
    }


def _handle_conflict(action, state, args, temp_dir, full_path, out_dir, rel_path,
                     page_id_map=None, all_page_names=None):
    """Handle conflict: write OneNote version as conflict file, keep Obsidian version."""
    page = action['page']
    key = action['key']
    entry = action['entry']

    xml_path = temp_dir / f'{page_key(page["id"])}.xml'
    if not xml_path.exists():
        return

    markdown, images, _has_ink = convert_page_xml(xml_path, page, args.skip_images, page_id_map)

    # Auto-wikilinks on conflict file too
    if all_page_names:
        markdown = _auto_wikify(markdown, all_page_names, page.get('display_name', page['name']))

    # Generate conflict filename
    today = datetime.now().strftime('%Y-%m-%d')
    base_name = page.get('display_name', sanitize_filename(page['name']))
    conflict_name = f'{base_name} (OneNote conflict {today}).md'
    conflict_path = full_path.parent / conflict_name

    # Handle same-day repeat conflicts
    counter = 2
    while _path_exists_safe(conflict_path):
        conflict_name = f'{base_name} (OneNote conflict {today} #{counter}).md'
        conflict_path = full_path.parent / conflict_name
        counter += 1

    # Add conflict notice to frontmatter
    conflict_header = (
        f'> [!warning] OneNote Conflict\n'
        f'> This file was exported from OneNote because both OneNote and your local\n'
        f'> file changed since the last sync. Your edits are preserved in:\n'
        f'> `{full_path.name}`\n\n'
    )
    # Insert after frontmatter. Guard against pages whose XML conversion
    # produced an opening `---` but no closing one (ink-only / image-only
    # pages) — otherwise str.index would abort the entire sync run.
    close_idx = markdown.find('---', 3) if markdown.startswith('---') else -1
    if close_idx != -1:
        end_idx = close_idx + 3
        markdown = markdown[:end_idx] + '\n\n' + conflict_header + markdown[end_idx:]
    else:
        markdown = conflict_header + markdown

    # Write conflict file
    _mkdir_safe(full_path.parent, exist_ok=True)
    _write_text_safe(conflict_path, markdown)

    # Write images for conflict file
    if images:
        att_dir = full_path.parent / ATTACHMENTS_FOLDER
        _mkdir_safe(att_dir, exist_ok=True)
        for img_name, img_data in images.items():
            _write_bytes_safe(att_dir / img_name, img_data)

    # Update state: keep active_file pointing to user's file, update timestamps
    active_path = Path(args.output_dir) / entry['active_file']
    state['pages'][key] = {
        'onenote_id': page['id'],
        'onenote_path': page['section_path'],
        'page_name': page['name'],
        'onenote_modified': page['modified'],
        'active_file': entry['active_file'],
        'content_hash': file_hash(active_path),
        'status': 'conflict',
    }
    if entry.get('vision_att_hash'):
        state['pages'][key]['vision_att_hash'] = entry['vision_att_hash']


# ============================================================================
# Main
# ============================================================================

def main():
    args = parse_args()

    print('=' * 60)
    print('  OneNote to Obsidian Sync')
    print('=' * 60)

    # Load canonical domain taxonomy from the vault (single source of truth,
    # kept fresh by 2nd-brain's audit_frontmatter reconciler). No fallback —
    # if the manifest is missing, domain inference is disabled for this run.
    _init_taxonomy(Path(args.output_dir))

    # Entity extraction is on by default — warn and disable if dictionaries not built
    if not args.no_entities:
        try:
            from entities.dictionaries import dictionaries_available
            if not dictionaries_available():
                print(
                    '\n  [!] Entity dictionaries not found — skipping entity extraction.'
                    '\n      To enable: download ontology files and run entity_data/build_dictionaries.py'
                    '\n      (See README: Biomedical Entity Extraction)'
                )
                args.no_entities = True
                args.no_entity_index = True
        except ImportError:
            args.no_entities = True
            args.no_entity_index = True

    # Validate API credentials upfront if AI features are requested
    if (args.vision_ai or args.ai_tags) and not args.dry_run:
        from vision_ai.client import _load_credentials
        import os
        _load_credentials()
        has_creds = (
            (os.environ.get('ANTHROPIC_AUTH_TOKEN') and os.environ.get('ANTHROPIC_BASE_URL'))
            or os.environ.get('ANTHROPIC_API_KEY')
        )
        if not has_creds:
            print(
                '\n  ERROR: --vision-ai / --ai-tags require Anthropic API credentials.'
                '\n  Set one of:'
                '\n    ANTHROPIC_API_KEY=sk-ant-...'
                '\n    ANTHROPIC_AUTH_TOKEN + ANTHROPIC_BASE_URL (corporate proxy)'
                '\n'
                '\n  See setup.md Step 4 for details.'
            )
            sys.exit(1)

    # Load existing sync state
    _mkdir_safe(args.output_dir, exist_ok=True)
    state = load_sync_state(args.output_dir)
    is_first_run = state.get('last_sync') is None

    if is_first_run:
        print(f'\n  First run — full export to: {args.output_dir}')
    else:
        print(f'\n  Incremental sync (last: {state["last_sync"][:19]})')

    # Create temp directory for export
    temp_dir = Path(tempfile.mkdtemp(prefix='onenote_sync_'))
    errors = []

    try:
        # Phase 1: Get hierarchy (always needed)
        print('\n[Phase 1] Exporting from OneNote via COM...')

        if is_first_run and not args.dry_run:
            # Full export: get hierarchy + all pages in one go
            errors, _ = run_powershell_export(temp_dir, page_ids=None)
        else:
            # Incremental or dry-run: only get hierarchy first
            temp_dir_ps = str(temp_dir).replace("'", "''")
            hierarchy_script = f'''[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$onenote = New-Object -ComObject OneNote.Application
$exportDir = '{temp_dir_ps}'
[string]$hierarchy = ""
$onenote.GetHierarchy("", 4, [ref]$hierarchy)
[System.IO.File]::WriteAllText("$exportDir\\hierarchy.xml", $hierarchy, [System.Text.Encoding]::UTF8)
Write-Output "DONE"
'''
            script_path = temp_dir / 'hierarchy_only.ps1'
            script_path.write_text(hierarchy_script, encoding='utf-8')
            subprocess.run(
                ['powershell', '-ExecutionPolicy', 'Bypass', '-File', str(script_path)],
                capture_output=True, text=True, encoding='utf-8', errors='replace'
            )
            print('  Hierarchy exported.')
            errors = []

        # Phase 2: Parse hierarchy
        print('\n[Phase 2] Parsing notebook structure...')
        hierarchy_path = temp_dir / 'hierarchy.xml'
        notebooks = parse_hierarchy(hierarchy_path)

        all_pages = collect_all_pages(notebooks, args.notebooks, args.exclude_notebooks)
        _enrich_display_names(all_pages)
        print(f'  Found {len(all_pages)} pages across {len(notebooks)} notebooks.')

        if args.notebooks:
            print(f'  Filtered to notebooks: {", ".join(args.notebooks)}')
        if args.exclude_notebooks:
            print(f'  Excluded notebooks: {", ".join(args.exclude_notebooks)}')

        # Phase 3: Determine and execute actions
        print('\n[Phase 3] Syncing...')

        if args.force_reconvert:
            if args.force_reconvert == 'obsidian':
                actions = [{'type': 'keep_obsidian', 'page': p, 'key': page_key(p['id'])}
                           for p in all_pages if page_key(p['id']) in state['pages']]
                new_pages = [p for p in all_pages if page_key(p['id']) not in state['pages']]
                actions += [{'type': 'new', 'page': p, 'key': page_key(p['id'])} for p in new_pages]
            else:
                actions = [{'type': 'update', 'page': p, 'key': page_key(p['id']),
                            'entry': state['pages'].get(page_key(p['id']), {})}
                           for p in all_pages if page_key(p['id']) in state['pages']]
                new_pages = [p for p in all_pages if page_key(p['id']) not in state['pages']]
                actions += [{'type': 'new', 'page': p, 'key': page_key(p['id'])} for p in new_pages]
            print(f'  Force reconvert (keep={args.force_reconvert}): {len(actions)} pages')
        elif is_first_run:
            # First run: all pages are "new"
            actions = [{'type': 'new', 'page': p, 'key': page_key(p['id'])} for p in all_pages]
        else:
            actions = determine_actions(state, all_pages, args)

        # Build page ID → display name map for resolving onenote:// links
        page_id_map = {p['id']: p.get('display_name', p['name'].strip()) for p in all_pages}
        # Build set of all display names for auto-wikilinks
        all_page_names = {p.get('display_name', p['name'].strip()) for p in all_pages}

        if args.dry_run:
            print_dry_run(actions, state, args)
        else:
            execute_actions(actions, state, args, temp_dir, page_id_map, all_page_names)
            state['last_run'] = {
                'ai_tags': args.ai_tags,
                'vision_ai': args.vision_ai,
                'entities': not args.no_entities,
                'dataview': args.dataview,
            }
            save_sync_state(state, args.output_dir)

            # Entity index generation (only in --dataview mode)
            if args.dataview and not args.no_entity_index and not args.dry_run:
                try:
                    from entities.index_generator import generate_entity_index
                    print('\n[Post-sync] Generating entity index...')
                    generate_entity_index(args.output_dir, state)
                except ImportError as e:
                    print(f'\n  [!] Entity index dependencies not available: {e}')
                except Exception as e:
                    print(f'\n  [!] Entity index generation failed: {e}')

            # Write manifest of top-level synced folders so downstream tools
            # (e.g. Claude agents) know which vault folders are owned by this
            # pipeline and must be treated as read-only.
            _write_synced_folders_manifest(args.output_dir, all_pages, args.vault_mode)

            # Summary
            by_type = {}
            for a in actions:
                by_type[a['type']] = by_type.get(a['type'], 0) + 1
            total = len(state.get('pages', {}))
            print(f'\n  Sync complete. {total} pages tracked.')
            if by_type:
                parts = [f'{v} {k}' for k, v in by_type.items()]
                print(f'  Actions: {", ".join(parts)}')

    finally:
        # Cleanup temp directory
        import shutil
        try:
            shutil.rmtree(temp_dir)
        except Exception:
            pass

    if errors:
        print(f'\n  Note: {len(errors)} page(s) had export errors (see above).')

    print('\nDone!')


def _write_synced_folders_manifest(output_dir: Path, all_pages: list, vault_mode: str) -> None:
    """Write _synced_folders.json listing top-level vault folders owned by this pipeline."""
    import datetime
    folders: set[str] = set()
    for page in all_pages:
        rel = compute_output_path(page, vault_mode)
        top = Path(rel).parts[0] if Path(rel).parts else None
        if top:
            folders.add(top)
    manifest = {
        'generated': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
        'description': (
            'Top-level vault folders written by onenote_to_obsidian.py. '
            'These are synced from OneNote and must be treated as read-only '
            'by all downstream tools and agents.'
        ),
        'synced_folders': sorted(folders),
    }
    manifest_path = Path(output_dir) / '_synced_folders.json'
    _write_text_safe(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False))
    print(f'  Manifest written: {manifest_path} ({len(folders)} folders)')


if __name__ == '__main__':
    main()
