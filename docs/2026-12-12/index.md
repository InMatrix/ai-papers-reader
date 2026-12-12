---
layout: default
title: 2026-12-12
permalink: /2026-12-12/
---

# 2026-12-12

## AI for Software Development

### GoodCodeBench: Evaluating Repository-Level Maintainability Agents from Real Code Reviews

**Relevance:** Benchmarks coding agents on maintainability issues drawn from real code reviews (modularity, API design, duplication, readability) rather than only test pass rates. It shows 51.5% of test-passing patches fail maintainability review, a useful finding for code-review-aware assistant design. It relies on LLM judges with static checks, so human review of its grading would strengthen it.

💡 **[Summary](2612.07307/)** 📄 **[Full paper](https://arxiv.org/pdf/2612.07307)**

### Can Coding Agents Build Search Engines?

**Relevance:** Evaluates coding agents on end-to-end search engine development, including adapting to task requirements, balancing quality against latency, and using validation feedback. These failure modes matter for developers who supervise and steer agent-written systems.

💡 **[Summary](2612.16984/)** 📄 **[Full paper](https://arxiv.org/pdf/2612.16984)**

### GitHubAD: A Full-History Test Collection for Tracing Vulnerabilities to Their Fixing Commits

**Relevance:** Supports security-oriented software development by helping locate the commit that fixes a disclosed CVE. It includes a human label check of 218 CVE-commit pairs, which ties it to verifying automated software-analysis outputs.

💡 **[Summary](2612.16034/)** 📄 **[Full paper](https://arxiv.org/pdf/2612.16034)**

## Harness Engineering

### Rethinking Search Agents Beyond Weights: Harness Evolution via Recursive Self-Improvement

**Relevance:** Directly treats the agent harness (retrieval tools, evidence memory, loop control, planning) as an evolvable artifact. It uses a layered decomposition, locked evaluation layers, and an inspectable edit ledger with a bottom-up diagnosis from execution signals. This fits the focus on editable harness components and making agent behavior diagnosable.

💡 **[Summary](2612.15230/)** 📄 **[Full paper](https://arxiv.org/pdf/2612.15230)**

### Perdura: The Model Decides, the Runtime Keeps State

**Relevance:** Argues for an explicit division of labor in which the harness maintains task state and shows the model a projection of it, rather than leaving state implicit in a transcript. This makes harness design and state inspection more legible, and it reports resumption from stored state after a mid-task kill.

💡 **[Summary](2612.05288/)** 📄 **[Full paper](https://arxiv.org/pdf/2612.05288)**

## Human-in-the-Loop Evaluation

No paper recommendations for this topic.

## Human-AI Collaboration

No paper recommendations for this topic.

## Simulated Users

No paper recommendations for this topic.

## Formal Methods for Agents

No paper recommendations for this topic.

