"""The AI side: model access, the tool-use loop, reviewers and the editor.

llm.py         Anthropic client, prompt caching, usage counts
loop.py        the tool-use loop every agent runs, with step/context budgets
tools.py       read-only repo tools: read_file, search_code, list_files, get_diff
untrusted.py   random boundary tags that fence untrusted text in prompts
reviewers.py   security / correctness / tests prompts and prompt building
editor.py      grounding, merging and rewording findings into one report
"""
