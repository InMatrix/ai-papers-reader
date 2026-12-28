import os
import re
import argparse
import json
import yaml
import time
import summarize_pdf
from llm_client import (
    claude_usage_summary,
    create_client,
    generate_text,
    load_config,
    resolve_model,
    resolve_provider,
)
from json_to_markdown import json_to_markdown


# Helper functions
def read_file(filename):
    with open(filename, "r") as file:
        return file.read()


def write_file(filename, content):
    os.makedirs(os.path.dirname(filename), exist_ok=True)
    with open(filename, "w") as file:
        file.write(content)


def update_status(paper_data_path, updates):
    """
    Updates the status.json file with the given updates.
    """
    status_file = "paper_data/status.json"
    data_filename = os.path.basename(paper_data_path)

    # Read existing status or create new
    if os.path.exists(status_file):
        try:
            with open(status_file, "r") as f:
                status_data = json.load(f)
        except json.JSONDecodeError:
            status_data = {}
    else:
        status_data = {}

    # Initialize entry if not present
    if data_filename not in status_data:
        status_data[data_filename] = {
            "initial_report_generated": False,
            "papers_summarized": {},
            "final_report_generated": False,
            "last_updated": "",
        }

    # Apply updates
    if "initial_report_generated" in updates:
        status_data[data_filename]["initial_report_generated"] = updates[
            "initial_report_generated"
        ]

    if "papers_summarized" in updates:
        # Merge dictionary updates
        if "papers_summarized" not in status_data[data_filename]:
            status_data[data_filename]["papers_summarized"] = {}
        status_data[data_filename]["papers_summarized"].update(
            updates["papers_summarized"]
        )

    if "final_report_generated" in updates:
        status_data[data_filename]["final_report_generated"] = updates[
            "final_report_generated"
        ]

    status_data[data_filename]["last_updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")

    # Write back to file
    with open(status_file, "w") as f:
        json.dump(status_data, f, indent=2)


def parse_model_response(response):
    try:
        # Remove leading and trailing whitespace
        response_text = response.text if hasattr(response, "text") else response
        cleaned_response = response_text.strip()

        # Remove markdown code fences if present
        # Handle ```json\n...\n``` format
        if cleaned_response.startswith("```json"):
            cleaned_response = cleaned_response[7:]  # Remove ```json
        # Handle ```\n...\n``` format
        elif cleaned_response.startswith("```"):
            cleaned_response = cleaned_response[3:]  # Remove ```

        # Remove trailing code fence
        if cleaned_response.endswith("```"):
            cleaned_response = cleaned_response[:-3]  # Remove ```

        # Remove any leading text before the JSON array/object starts
        # Find the first occurrence of [ or {
        start_idx = -1
        for i, char in enumerate(cleaned_response):
            if char in ["{", "["]:
                start_idx = i
                break

        if start_idx > 0:
            cleaned_response = cleaned_response[start_idx:]

        # Strip again after all processing
        cleaned_response = cleaned_response.strip()

        # Parse the cleaned response as JSON
        response_json = json.loads(cleaned_response)
    except json.JSONDecodeError as e:
        # Print detailed error information
        print(f"JSON decode error: {str(e)}")

        # Print context around error position
        error_pos = e.pos
        start = max(0, error_pos - 40)
        end = min(len(cleaned_response), error_pos + 40)
        print(
            f"Context: ...{cleaned_response[start:error_pos]}>>>ERROR HERE>>>{cleaned_response[error_pos:end]}..."
        )

        # Save the problematic response to a file for inspection
        debug_file = "error_response.txt"
        with open(debug_file, "w") as f:
            f.write(cleaned_response)
        print(f"Full response saved to '{debug_file}' for inspection")

        raise ValueError(f"The response is not a valid JSON string: {str(e)}")

    return response_json


def is_relevant(
    summary,
    topic_description,
    client,
    provider="gemini",
    model=None,
    threshold=0.5,
):
    """
    Check if the summary is relevant to the topic description using the AI model.
    """
    prompt = f"""Is the following paper summary relevant to the topic description?

Summary: {summary}

Topic Description: {topic_description}

Answer with ONLY a single number between 0 and 1 representing the relevance score. 
Do not include any other text, explanation, or JSON formatting. 
    Just output the number, for example: 0.9"""
    
    provider = resolve_provider(provider)
    model = resolve_model(provider, model)
    response_text = generate_text(client, prompt, provider=provider, model=model)
    # The Gemini free tier has a rate limit of 15 RPM
    if provider == "gemini":
        time.sleep(5)
    relevance_score = float(response_text.strip())
    return relevance_score


def inflate_prompt(
    prompt_template_path, paper_data_path, topics_path="prompts/_topics.yaml"
):
    """
    Generates a prompt by replacing placeholders in a template with actual data.

    Args:
        prompt_template_path (str): The file path to the prompt template.
        paper_data_path (str): The file path to the paper data.
        topics_path (str, optional): The file path to the topics data. Defaults to "prompts/_topics.yaml".

    Returns:
        str: The generated prompt with placeholders replaced by actual data.
    """
    prompt_template = read_file(prompt_template_path)
    paper_data = read_file(paper_data_path)

    # Read topics from YAML file
    with open(topics_path, "r") as file:
        topics = yaml.safe_load(file)

    # Convert topics to a string format suitable for the prompt
    topics_str = "\n".join(
        [
            f"{index + 1}. {topic['topic']}\n{topic['description']}"
            for index, topic in enumerate(topics)
        ]
    )

    replacements = {"{paper_data}": paper_data, "{topics}": topics_str}
    prompt = re.sub(
        r"\{paper_data\}|\{topics\}",
        lambda match: replacements[match.group(0)],
        prompt_template,
    )
    return prompt, topics


def generate_report(
    client,
    prompt,
    topics,
    paper_data_path,
    date_string,
    report_path,
    skip_summary=False,
    provider="gemini",
    model=None,
):
    # generate paper recommendations in json format
    provider = resolve_provider(provider)
    model = resolve_model(provider, model)
    response_text = generate_text(
        client,
        prompt,
        provider=provider,
        model=model,
        json_output=True,
        temperature=0.7,
    )
    response_json = parse_model_response(response_text)

    # Defensively strip leading list numbers (e.g. "6. Formal Methods for Agents")
    # if the model echoed the numbered prefix from inflate_prompt().
    canonical_topics = {t["topic"] for t in topics}
    for topic in response_json:
        name = topic.get("topic")
        if isinstance(name, str) and name not in canonical_topics:
            stripped = re.sub(r"^\d+\.\s*", "", name).strip()
            if stripped in canonical_topics:
                topic["topic"] = stripped

    # helper to generate and save markdown
    def save_markdown(data):
        content = json_to_markdown(data, date_string)
        content = f"---\nlayout: default\ntitle: {date_string}\npermalink: /{date_string}/\n---\n\n{content}"
        write_file(report_path, content)
        return content

    # Save initial report
    markdown_content = save_markdown(response_json)
    update_status(paper_data_path, {"initial_report_generated": True})

    failed_papers = []

    if not skip_summary:
        summary_save_location = os.path.join("docs", date_string)
        kept_summaries = set()
        dropped_papers = {}

        for topic in response_json:
            topic_description = next(
                (t["description"] for t in topics if t["topic"] == topic["topic"]), None
            )
            if not topic_description:
                print(f"Warning: Topic description not found for {topic['topic']}")
                # None of this topic's papers get a summary or relevance check
                failed_papers.extend(paper.get("title") for paper in topic["papers"])
                continue

            # Iterate over a copy to allow modification of the original list
            papers_to_process = list(topic["papers"])

            for paper in papers_to_process:
                try:
                    summary_path = summarize_pdf.get_summary_path(
                        paper["url"], summary_save_location
                    )
                    summary_content = summarize_pdf.pdf_to_summary(
                        paper["url"],
                        summary_path,
                        client=client,
                        provider=provider,
                        model=model,
                    )

                    if summary_path and summary_content:
                        # Write summary to file
                        with open(summary_path, "w") as file:
                            file.write(summary_content)
                        print(
                            f"Saved a summary of the paper {paper['title']} to {summary_path}"
                        )

                        relevance_score = is_relevant(
                            summary_content,
                            topic_description,
                            client,
                            provider=provider,
                            model=model,
                        )

                        if relevance_score >= 0.5:
                            # Relevant: update paper details
                            paper["summary_path"] = summary_path.replace(
                                f"{summary_save_location}/", ""
                            )
                            paper["summary_content"] = summary_content
                            kept_summaries.add(summary_path)
                            update_status(
                                paper_data_path,
                                {"papers_summarized": {paper["url"]: True}},
                            )
                        else:
                            # Irrelevant: remove from original list
                            print(
                                f"Dropped paper '{paper.get('title')}' from topic '{topic['topic']}' with relevance score: {relevance_score}"
                            )
                            topic["papers"].remove(paper)
                            dropped_papers[paper["url"]] = summary_path
                    else:
                        print(f"Failed to generate summary for {paper.get('title')}")
                        failed_papers.append(paper.get("title"))

                except Exception as e:
                    print(f"Error processing paper {paper.get('title')}: {e}")
                    failed_papers.append(paper.get("title"))

                # Save markdown after every paper processed
                markdown_content = save_markdown(response_json)

        # Topics that list the same paper share its summary file, so a dropped
        # paper's file is deleted only if no topic kept the paper. Until then a
        # later topic reuses the file instead of summarizing the paper again.
        for url, summary_path in dropped_papers.items():
            if summary_path not in kept_summaries:
                if os.path.exists(summary_path):
                    os.remove(summary_path)
                update_status(paper_data_path, {"papers_summarized": {url: False}})

    if failed_papers:
        # The report is saved without these papers' summaries, and is left
        # unfinished so the retrigger workflow redoes the week. Raising makes
        # the run exit non-zero instead of passing as a clean success. A paper
        # listed under two topics is reported once.
        update_status(paper_data_path, {"final_report_generated": False})
        failed_papers = list(dict.fromkeys(failed_papers))
        raise RuntimeError(
            f"Could not summarize {len(failed_papers)} paper(s): "
            + "; ".join(str(title) for title in failed_papers)
        )

    update_status(paper_data_path, {"final_report_generated": True})
    return markdown_content


def report_api_spend(date_string, provider, model):
    """Print the run's estimated Claude spend and add it to the GitHub job summary."""
    if provider != "claude":
        return

    # A run that failed before Claude returned any reply still gets a line.
    usage_lines = claude_usage_summary() or [f"{model}: no completed requests"]
    for usage in usage_lines:
        line = f"API spend for the {date_string} report: {usage}"
        print(line)
        # GitHub Actions shows what is written here on the run's summary page.
        summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a") as file:
                file.write(f"{line}\n\n")


def extract_date_from_paper_data_path(paper_data_path):
    return os.path.basename(paper_data_path).split("_")[-1].split(".")[0]


def get_most_recent_file(directory):
    files = [
        os.path.join(directory, f)
        for f in os.listdir(directory)
        if os.path.isfile(os.path.join(directory, f))
    ]
    if not files:
        raise FileNotFoundError(f"No files found in {directory}")
    return max(files, key=os.path.getmtime)


def setup_argparse():
    parser = argparse.ArgumentParser(description="Generate paper report")
    parser.add_argument("--paper_data_path", help="Path to paper data file")
    parser.add_argument("--report_path", help="Path to output report file")
    parser.add_argument(
        "--skip_summary", action="store_true", help="Skip the summarization step"
    )
    parser.add_argument(
        "--provider",
        choices=["gemini", "deepseek", "claude"],
        help="One-off provider override (default: config.yaml)",
    )
    parser.add_argument(
        "--model",
        help="One-off model override (default: config.yaml)",
    )
    return parser


def main():
    parser = setup_argparse()
    args = parser.parse_args()

    if args.paper_data_path is None:
        paper_data_dir = "paper_data"
        args.paper_data_path = get_most_recent_file(paper_data_dir)
        print(f"Using the most recent file: {args.paper_data_path}")

    date_string = extract_date_from_paper_data_path(args.paper_data_path)

    if args.report_path is None:
        report_dir = os.path.join("docs", date_string)
        os.makedirs(report_dir, exist_ok=True)  # Create the folder if it doesn't exist
        args.report_path = os.path.join(report_dir, "index.md")

    prompt_template_path = "prompts/recommend_papers.txt"

    config = load_config()
    provider = resolve_provider(args.provider, config=config)
    model = resolve_model(provider, args.model, config=config)
    client = create_client(provider)

    prompt, topics = inflate_prompt(prompt_template_path, args.paper_data_path)

    # Initialize status entry
    update_status(args.paper_data_path, {})

    try:
        generate_report(
            client,
            prompt,
            topics,
            args.paper_data_path,
            date_string,
            args.report_path,
            skip_summary=args.skip_summary,
            provider=provider,
            model=model,
        )
    finally:
        # Report the spend even when the run fails partway.
        report_api_spend(date_string, provider, model)

    print(f"Report generated and saved to {args.report_path}")


if __name__ == "__main__":
    """
    Command-line Usage:

    python generate_report.py [OPTIONS]

    Options:
      --paper_data_path PATH   Path to the paper data file. If not provided, the most recent file in the 'paper_data' directory will be used.
      --report_path PATH       Path to save the generated report. If not provided, the report will be saved in 'docs/<date_string>/index.md'.
      --skip_summary           Skip the summarization step. Use this flag to bypass generating summaries for papers.

    Examples:
      1. Generate a report using the most recent paper data file and default settings:
         python generate_report.py

      2. Generate a report for a specific paper data file:
         python generate_report.py --paper_data_path paper_data/sample_papers_20231001.json

      3. Generate a report and save it to a specific location:
         python generate_report.py --paper_data_path paper_data/sample_papers_20231001.json --report_path docs/custom_report.md

      4. Generate a report without summarizing papers:
         python generate_report.py --skip_summary
    """
    main()
