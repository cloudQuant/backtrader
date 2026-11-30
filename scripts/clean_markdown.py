#!/usr/bin/env python3
"""Markdown format cleaner script.

This script fixes formatting issues in Markdown files to ensure they comply
with standard Markdown linting rules (markdownlint).
"""

import os
import re
import sys
import argparse
from pathlib import Path
from typing import List, Tuple


class MarkdownCleaner:
    """Markdown format cleaner.

    This class provides methods to clean and fix common Markdown formatting
    issues including trailing whitespace, heading spacing, list formatting,
    code block spacing, and more.
    """

    def __init__(self) -> None:
        """Initialize the MarkdownCleaner with counters for tracking changes."""
        self.fixes_applied = 0
        self.files_processed = 0

    def clean_file(self, file_path: Path) -> Tuple[bool, List[str]]:
        """Apply conservative prose formatting without altering Markdown syntax.

        Fenced and indented code, inline code, link/reference lines, URLs and
        HTML are kept byte-for-byte, including their line endings. Ambiguous
        lines are skipped instead of guessing their Markdown semantics.
        """
        import os
        import tempfile

        original = file_path.read_bytes()
        try:
            text = original.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            try:
                text = original.decode("gbk")
                encoding = "gbk"
            except UnicodeDecodeError:
                return False, [f"Unable to read file encoding: {file_path}"]

        lines = text.splitlines(keepends=True)
        # A link target or code span may cross a line boundary. Protect its
        # entire paragraph, rather than only the line containing punctuation.
        protected = set()
        paragraph = []

        def protect_paragraph():
            if any(re.search(r"[`\[\]<>]|https?://|www\.", lines[i]) for i in paragraph):
                protected.update(paragraph)
            paragraph.clear()

        for i, line in enumerate(lines):
            if not line.strip() or re.match(r"^ {0,3}(?:`{3,}|~{3,})", line):
                protect_paragraph()
            else:
                paragraph.append(i)
        protect_paragraph()
        changed = []
        fence_char = None
        fence_length = 0
        frontmatter = bool(lines and lines[0].lstrip("\ufeff").strip() == "---")
        for index, line in enumerate(lines):
            if frontmatter:
                changed.append(line)
                if index and line.strip() in ("---", "..."):
                    frontmatter = False
                continue
            fence = re.match(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)", line)
            if fence_char:
                changed.append(line)
                if fence and fence.group(1)[0] == fence_char and len(fence.group(1)) >= fence_length and not fence.group(2).strip():
                    fence_char = None
                continue
            if fence:
                fence_char, fence_length = fence.group(1)[0], len(fence.group(1))
                changed.append(line)
                continue
            if index in protected or line.startswith(("    ", "\t")):
                changed.append(line)
                continue
            # Preserve explicit Markdown hard-break spaces and all newlines.
            cleaned = re.sub(r"^(#{1,6})([^ #\r\n])", r"\1 \2", line)
            cleaned = re.sub(r"([\u4e00-\u9fff])([A-Za-z0-9])", r"\1 \2", cleaned)
            cleaned = re.sub(r"([A-Za-z0-9])([\u4e00-\u9fff])", r"\1 \2", cleaned)
            changed.append(cleaned)

        payload = "".join(changed).encode(encoding)
        if payload == original:
            return False, []
        temp_name = None
        try:
            with tempfile.NamedTemporaryFile(dir=file_path.parent, prefix=".markdown-clean-", delete=False) as temp:
                temp_name = temp.name
                temp.write(payload)
                temp.flush()
                os.fsync(temp.fileno())
            os.chmod(temp_name, file_path.stat().st_mode & 0o7777)
            os.replace(temp_name, file_path)
            temp_name = None
        finally:
            if temp_name is not None:
                os.unlink(temp_name)
        self.fixes_applied += 1
        return True, ["Format safe prose and headings"]

    def find_markdown_files(self, directory: Path,
                           exclude_patterns: List[str] = None) -> List[Path]:
        """Find all Markdown files in a directory.

        Args:
            directory: Directory to search for Markdown files.
            exclude_patterns: List of patterns to exclude from search.

        Returns:
            List of Path objects for found Markdown files.
        """
        if exclude_patterns is None:
            exclude_patterns = [
                'node_modules',
                '.git',
                'venv',
                '.venv',
                '__pycache__',
                '.pytest_cache'
            ]

        markdown_files = []

        for md_file in directory.rglob('*.md'):
            # Check if should be excluded
            should_exclude = False
            for pattern in exclude_patterns:
                if pattern in str(md_file):
                    should_exclude = True
                    break

            if not should_exclude:
                markdown_files.append(md_file)

        return sorted(markdown_files)

    def clean_directory(self, directory: Path, dry_run: bool = False) -> None:
        """Clean all Markdown files in a directory.

        Args:
            directory: Target directory containing Markdown files.
            dry_run: If True, only check files without modifying them.
        """
        markdown_files = self.find_markdown_files(directory)

        if not markdown_files:
            print("No Markdown files found")
            return

        print(f"Found {len(markdown_files)} Markdown file(s)")

        if dry_run:
            print("\nDry run mode - files will not be modified\n")
        else:
            print("\nStarting Markdown file cleaning\n")

        for file_path in markdown_files:
            relative_path = file_path.relative_to(directory)

            if dry_run:
                # Dry run mode: only check without modifying
                try:
                    with open(file_path, 'r', encoding='utf-8') as f:
                        content = f.read()
                except UnicodeDecodeError:
                    try:
                        with open(file_path, 'r', encoding='gbk') as f:
                            content = f.read()
                    except UnicodeDecodeError:
                        print(f"Unable to read file encoding: {relative_path}")
                        continue

                # Check if fixes are needed
                needs_fix = False
                issues = []

                if re.search(r' +$', content, re.MULTILINE):
                    issues.append("trailing whitespace")
                    needs_fix = True

                if re.search(r'\n{4,}', content):
                    issues.append("excessive blank lines")
                    needs_fix = True

                if re.search(r'^#{1,6}[^ #\n]', content, re.MULTILINE):
                    issues.append("heading format")
                    needs_fix = True

                if re.search(r'^( *)[-*+][^ \n]', content, re.MULTILINE):
                    issues.append("list format")
                    needs_fix = True

                # Check blank line issues around lists
                lines = content.split('\n')
                for i, line in enumerate(lines):
                    # Check ordered and unordered lists
                    if re.match(r'^( *)-[ \t]', line) or re.match(r'^( *)\d+\.[ \t]', line):
                        # Check previous line
                        if (i > 0 and
                            lines[i-1].strip() != '' and
                            not re.match(r'^( *)-[ \t]', lines[i-1]) and
                            not re.match(r'^( *)\d+\.[ \t]', lines[i-1]) and
                            not re.match(r'^#{1,6} ', lines[i-1])):
                            issues.append("missing blank line before list")
                            needs_fix = True
                            break

                if needs_fix:
                    print(f"Needs fix: {relative_path} - {', '.join(issues)}")
                else:
                    print(f"OK: {relative_path}")
            else:
                # Actual cleaning mode
                has_changes, fixes = self.clean_file(file_path)
                self.files_processed += 1

                if has_changes:
                    print(f"Fixed: {relative_path} - {', '.join(fixes)}")
                else:
                    print(f"OK: {relative_path} - no fixes needed")

        if not dry_run:
            print(f"\nCleaning complete:")
            print(f"   Files processed: {self.files_processed}")
            print(f"   Fixes applied: {self.fixes_applied}")
        else:
            print(f"\nCheck complete: {len(markdown_files)} file(s)")


def main() -> None:
    """Main entry point for the Markdown cleaner script.

    Parses command line arguments and initiates the cleaning process.
    """
    parser = argparse.ArgumentParser(
        description="Markdown format cleaning tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Example usage:
  python clean_markdown.py                    # Clean current directory
  python clean_markdown.py --dry-run          # Dry run mode
  python clean_markdown.py /path/to/docs      # Clean specific directory
  python clean_markdown.py README.md          # Clean single file
        """
    )

    parser.add_argument(
        'path',
        nargs='?',
        default='.',
        help='File or directory path to clean (default: current directory)'
    )

    parser.add_argument(
        '--dry-run',
        action='store_true',
        help='Dry run mode, only check without modifying files'
    )

    parser.add_argument(
        '--version',
        action='version',
        version='Markdown Cleaner 1.0.0'
    )

    args = parser.parse_args()

    # Resolve path
    target_path = Path(args.path).resolve()

    if not target_path.exists():
        print(f"Error: Path does not exist - {target_path}")
        sys.exit(1)

    cleaner = MarkdownCleaner()

    try:
        if target_path.is_file():
            # Handle single file
            if target_path.suffix.lower() != '.md':
                print(f"Error: Not a Markdown file - {target_path}")
                sys.exit(1)

            print(f"Cleaning file: {target_path.name}")

            if args.dry_run:
                print("Dry run mode - file will not be modified")
                # Add single file dry run logic here if needed
            else:
                has_changes, fixes = cleaner.clean_file(target_path)
                if has_changes:
                    print(f"Fixed: {', '.join(fixes)}")
                else:
                    print("No fixes needed")
        else:
            # Handle directory
            print(f"Cleaning directory: {target_path}")
            cleaner.clean_directory(target_path, args.dry_run)

    except KeyboardInterrupt:
        print("\n\nOperation interrupted by user")
        sys.exit(1)
    except Exception as e:
        print(f"\nError occurred: {e}")
        sys.exit(1)


if __name__ == '__main__':
    main()
