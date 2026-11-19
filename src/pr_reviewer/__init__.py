"""Multi-agent pull request reviewer.

Layout (data flows top to bottom):

    change/      get the diff: Git, GitHub PRs, secret filtering
    agents/      review it: reviewers, tool-use loop, editor, model client
    output/      present it: Markdown report, terminal summary
    frontends/   drive it: CLI, web UI and API
    evals/       score it: labeled sample changes (pr-review-eval)
    models.py    the data types shared by all of the above
"""
