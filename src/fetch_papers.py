import requests
import datetime

# get papers metadata from endpoint
def get_daily_papers_metadata():
    """
    Retrieves metadata of the Hugging Face daily papers.

    Returns:
        list: A list of dictionaries containing paper metadata.
    """
    base_url = "https://huggingface.co/api/daily_papers"

    all_papers = []
    response = requests.get(base_url)

    if response.status_code != 200:
        raise Exception(f"Error: {response.status_code}")

    papers = response.json()
    all_papers.extend(papers)

    return all_papers

def format_papers_metadata(papers_metadata):
    """Format fetched Hugging Face daily papers into the text metadata format."""
    lines = []
    for paper in papers_metadata:
        lines.append(f"Title: {paper['title']}\n")
        lines.append(f"PDF: https://arxiv.org/pdf/{paper['paper']['id']}\n")
        summary = paper['paper']['summary'].replace('\n', ' ')
        lines.append(f"Summary: {summary}\n")
        lines.append("---\n")
    return "".join(lines)


def main():
    # save metadata to variable
    papers_metadata = get_daily_papers_metadata()

    # Get the current date
    current_date = datetime.datetime.now().strftime('%Y-%m-%d')

    # save the paper metadata to a file with the current date in the filename
    filename = f'paper_data/paper_metadata_{current_date}.txt'
    with open(filename, 'w') as file:
        file.write(format_papers_metadata(papers_metadata))
    print(f"Papers metadata fetched and saved to: {filename}")


if __name__ == "__main__":
    main()
