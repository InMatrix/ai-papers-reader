import os
import yaml

# Format link title as "Report YYYY-MM-DD"
def formatTitle(file_path):
    parts = file_path[5:-3].split('_')
    return ' '.join(word.capitalize() for word in parts)    

def collect_markdown_files(docs_dir="docs"):
    """Collect dated report index entries sorted newest-first."""
    docs_root = os.path.normpath(docs_dir)
    markdown_files = []
    for root, _, files in os.walk(docs_root):
        if "_site" in os.path.relpath(root, docs_root).split(os.sep):
            continue
        if os.path.normpath(root) == docs_root:
            # skip docs/index.md
            continue
        for file in files:
            if file.endswith(".md") and file.startswith("index"):
                report_date = os.path.relpath(root, docs_root)
                markdown_files.append({
                    "title": report_date,
                    "url": report_date
                })

    markdown_files.sort(key=lambda x: x.get("title"), reverse=True)
    return markdown_files


def main(docs_dir="docs", output_path=None):
    markdown_files = collect_markdown_files(docs_dir)
    target = output_path or os.path.join(docs_dir, "_data", "markdown_files.yml")
    with open(target, "w") as outfile:
        yaml.dump(markdown_files, outfile, default_flow_style=False)

    print("Markdown files list updated")


if __name__ == "__main__":
    main()