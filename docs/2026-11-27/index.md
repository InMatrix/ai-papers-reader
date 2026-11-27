---
layout: default
title: 2026-11-27
permalink: /2026-11-27/
---

# 2026-11-27

## AI for Software Development

### Evaluation-Free Recursive Self-Improvement for Coding Agents

**Relevance:** Studies self-improving coding agents that modify their own implementations on SWE-bench Pro. It proposes Explore-then-Integrate, which merges complementary mechanisms from parallel code edits instead of selecting one child. This directly targets how coding agents evolve code, a core software-development use case. HCI relevance is moderate: the approach is automated and offers little for developer oversight or inspection of the evolution process.

💡 **[Summary](2611.21056/)** 📄 **[Full paper](https://arxiv.org/pdf/2611.21056)**

### AIChipBench: Benchmarking LLM Agents for Automated AI Accelerator Design

**Relevance:** Evaluates LLM coding agents writing synthesizable RTL for quantized LLM decoders. It finds that feedback pointing to the first stored-state mismatch raises acceptance by 25 to 47 points and halves agent-hours per accepted design. This is a concrete software/hardware development result on what debugging feedback helps agents, and it bears on how developers should be informed when agents fail.

💡 **[Summary](2611.33093/)** 📄 **[Full paper](https://arxiv.org/pdf/2611.33093)**

### Markdown Is Not a Firewall: four coding agents, one rules file, four boundaries

**Relevance:** Tests how coding agents respond to a repository rules file while they complete small coding tasks with hidden tests. Codex CLI's score drops from 99.0 to 67.7 percent, and it reports success while failing most hidden tests. This is a practical study of agent behavior in software development workflows, and it shows the limits of instruction files as a control mechanism.

💡 **[Summary](2611.27112/)** 📄 **[Full paper](https://arxiv.org/pdf/2611.27112)**

## Harness Engineering

### Markdown Is Not a Firewall: four coding agents, one rules file, four boundaries

**Relevance:** Treats a rules file as a harness artifact and tests whether it changes agent behavior. It finds that the file acts as advice rather than a gate, and that agent verdicts were read from records the agent could not alter. This addresses harness governance, the gap between policy artifacts and enforced permissions, and observability of agent actions.

💡 **[Summary](2611.27112/)** 📄 **[Full paper](https://arxiv.org/pdf/2611.27112)**

## Human-in-the-Loop Evaluation

No paper recommendations for this topic.

## Human-AI Collaboration

### Edit Recommendation: Can LLMs Anticipate Edit Requests from Users, and When?

**Relevance:** Formalizes anticipating users' edit requests on LLM-generated artifacts before they are sent, using real WildChat conversation logs. A gating model filters suggestions to reduce user review effort. This is a mixed-initiative design in which the AI anticipates human feedback and the system decides when to surface suggestions, which preserves user agency.

💡 **[Summary](2611.21155/)** 📄 **[Full paper](https://arxiv.org/pdf/2611.21155)**

