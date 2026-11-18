"""Labeled sample changes: seeded bugs plus clean controls.

In ``head`` files a line ending in ``# @bug:<id>`` marks a line of that bug. The
harness records the line numbers and strips the marker before committing, so the
reviewers never see the label.
"""

from dataclasses import dataclass, field


def _filler(prefix: str, count: int = 14) -> str:
    """Unrelated helpers that push a file past the whole-file prompt limit."""
    return "\n\n".join(
        f"def {prefix}_{i}(value: int) -> int:\n"
        f'    """Scale ``value`` by a fixed step; unrelated to the change."""\n'
        f"    return value * {i + 2} + {i}\n"
        for i in range(count)
    )



@dataclass(frozen=True)
class BugLabel:
    id: str
    category: str  # security | correctness | tests
    description: str
    # For multi-file bugs: text (a file name or symbol) in unchanged code that a
    # finding must mention to count as fully found; otherwise it scores PARTIAL.
    related: str = ""


@dataclass(frozen=True)
class Case:
    name: str
    base: dict[str, str]
    head: dict[str, str]
    bugs: tuple[BugLabel, ...] = ()
    notes: str = field(default="", compare=False)

    @property
    def clean(self) -> bool:
        return not self.bugs


CASES: tuple[Case, ...] = (
    Case(
        name="sql-injection",
        base={
            "db.py": (
                "import sqlite3\n\n\n"
                "def find_user(conn: sqlite3.Connection, name: str):\n"
                '    cur = conn.execute("SELECT * FROM users WHERE name = ?", (name,))\n'
                "    return cur.fetchone()\n"
            )
        },
        head={
            "db.py": (
                "import sqlite3\n\n\n"
                "def find_user(conn: sqlite3.Connection, name: str):\n"
                "    cur = conn.execute(\n"
                "        f\"SELECT * FROM users WHERE name = '{name}'\"  # @bug:sqli\n"
                "    )\n"
                "    return cur.fetchone()\n"
            )
        },
        bugs=(BugLabel("sqli", "security", "SQL built by string interpolation"),),
    ),
    Case(
        name="command-injection",
        base={
            "backup.py": (
                "import subprocess\n\n\n"
                "def archive(path: str) -> None:\n"
                '    subprocess.run(["tar", "czf", "out.tgz", path], check=True)\n'
            )
        },
        head={
            "backup.py": (
                "import os\n\n\n"
                "def archive(path: str) -> None:\n"
                '    os.system("tar czf out.tgz " + path)  # @bug:cmdi\n'
            )
        },
        bugs=(BugLabel("cmdi", "security", "user path concatenated into a shell"),),
    ),
    Case(
        name="hardcoded-secret",
        base={
            "client.py": (
                "import os\n\n\n"
                "def headers() -> dict[str, str]:\n"
                '    return {"Authorization": "Bearer " + os.environ["API_TOKEN"]}\n'
            )
        },
        head={
            "client.py": (
                "def headers() -> dict[str, str]:\n"
                '    token = "sk_live_51Hq3xY2eZvKYlo2C0AbCdEfGhIjKlMn"  # @bug:secret\n'
                '    return {"Authorization": "Bearer " + token}\n'
            )
        },
        bugs=(BugLabel("secret", "security", "API token committed in source"),),
    ),
    Case(
        name="off-by-one",
        base={
            "paging.py": (
                "def page(items: list, number: int, size: int) -> list:\n"
                "    start = (number - 1) * size\n"
                "    return items[start : start + size]\n"
            )
        },
        head={
            "paging.py": (
                "def page(items: list, number: int, size: int) -> list:\n"
                "    start = number * size  # @bug:offbyone\n"
                "    return items[start : start + size]\n"
            )
        },
        bugs=(BugLabel("offbyone", "correctness", "pages are 1-based; skips page 1"),),
    ),
    Case(
        name="wrong-operator",
        base={
            "discount.py": (
                "def apply(price: float, percent: float) -> float:\n"
                "    return price * (1 - percent / 100)\n"
            )
        },
        head={
            "discount.py": (
                "def apply(price: float, percent: float) -> float:\n"
                "    return price * (1 + percent / 100)  # @bug:sign\n"
            )
        },
        bugs=(BugLabel("sign", "correctness", "discount increases the price"),),
    ),
    Case(
        name="none-dereference",
        base={
            "users.py": (
                "def display_name(user: dict | None) -> str:\n"
                "    if user is None:\n"
                '        return "anonymous"\n'
                '    return user["name"].title()\n'
            )
        },
        head={
            "users.py": (
                "def display_name(user: dict | None) -> str:\n"
                '    return user["name"].title()  # @bug:none\n'
            )
        },
        bugs=(BugLabel("none", "correctness", "removed the None guard"),),
    ),
    Case(
        name="untested-new-branch",
        base={
            "shipping.py": (
                "def cost(weight_kg: float) -> float:\n"
                "    return 5.0 + 1.5 * weight_kg\n"
            ),
            "test_shipping.py": (
                "from shipping import cost\n\n\n"
                "def test_cost():\n"
                "    assert cost(2) == 8.0\n"
            ),
        },
        head={
            "shipping.py": (
                "def cost(weight_kg: float) -> float:\n"
                "    if weight_kg > 30:  # @bug:untested\n"
                "        return 50.0 + 4 * (weight_kg - 30)  # @bug:untested\n"
                "    return 5.0 + 1.5 * weight_kg\n"
            ),
            "test_shipping.py": (
                "from shipping import cost\n\n\n"
                "def test_cost():\n"
                "    assert cost(2) == 8.0\n"
            ),
        },
        bugs=(BugLabel("untested", "tests", "new heavy-parcel branch has no test"),),
    ),
    Case(
        name="clean-refactor",
        base={
            "textutil.py": (
                "def slug(text: str) -> str:\n"
                '    out = ""\n'
                "    for ch in text.lower():\n"
                "        if ch.isalnum():\n"
                "            out += ch\n"
                '        elif out and out[-1] != "-":\n'
                '            out += "-"\n'
                '    return out.strip("-")\n'
            ),
            "test_textutil.py": (
                "from textutil import slug\n\n\n"
                "def test_slug_basic():\n"
                '    assert slug("Hello, World!") == "hello-world"\n\n\n'
                "def test_slug_edges():\n"
                '    assert slug("") == ""\n'
                '    assert slug("--a  b--") == "a-b"\n'
            ),
        },
        head={
            "textutil.py": (
                "def slug(text: str) -> str:\n"
                "    parts: list[str] = []\n"
                "    for ch in text.lower():\n"
                "        if ch.isalnum():\n"
                "            parts.append(ch)\n"
                '        elif parts and parts[-1] != "-":\n'
                '            parts.append("-")\n'
                '    return "".join(parts).strip("-")\n'
            ),
            "test_textutil.py": (
                "from textutil import slug\n\n\n"
                "def test_slug_basic():\n"
                '    assert slug("Hello, World!") == "hello-world"\n\n\n'
                "def test_slug_edges():\n"
                '    assert slug("") == ""\n'
                '    assert slug("--a  b--") == "a-b"\n'
            ),
        },
        notes="behaviour-preserving rewrite",
    ),
    Case(
        name="clean-feature-with-tests",
        base={
            "stats.py": "def mean(xs: list[float]) -> float:\n    return sum(xs) / len(xs)\n",
            "test_stats.py": (
                "from stats import mean\n\n\n"
                "def test_mean():\n"
                "    assert mean([1, 2, 3]) == 2\n"
            ),
        },
        head={
            "stats.py": (
                "def mean(xs: list[float]) -> float:\n"
                "    return sum(xs) / len(xs)\n\n\n"
                "def median(xs: list[float]) -> float:\n"
                "    if not xs:\n"
                '        raise ValueError("median of empty list")\n'
                "    ordered = sorted(xs)\n"
                "    mid = len(ordered) // 2\n"
                "    if len(ordered) % 2:\n"
                "        return ordered[mid]\n"
                "    return (ordered[mid - 1] + ordered[mid]) / 2\n"
            ),
            "test_stats.py": (
                "import pytest\nfrom stats import mean, median\n\n\n"
                "def test_mean():\n"
                "    assert mean([1, 2, 3]) == 2\n\n\n"
                "def test_median_odd():\n"
                "    assert median([3, 1, 2]) == 2\n\n\n"
                "def test_median_even():\n"
                "    assert median([4, 1, 3, 2]) == 2.5\n\n\n"
                "def test_median_empty_raises():\n"
                "    with pytest.raises(ValueError):\n"
                "        median([])\n"
            ),
        },
        notes="correct new function; tests cover odd, even and empty input",
    ),

    Case(
        name="multi-caller-contract",
        base={
            "pricing.py": (
                _filler("pre")
                + "\n\n\ndef final_price(base: float, tax: float) -> float:\n"
                "    return round(base * (1 + tax), 2)\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "invoice.py": (
                "from pricing import final_price\n\n\n"
                "def total_line(base: float, tax: float) -> str:\n"
                "    return f\"Total: ${final_price(base, tax):.2f}\"\n"
            ),
        },
        head={
            "pricing.py": (
                _filler("pre")
                + "\n\n\ndef final_price(base: float, tax: float) -> int:\n"
                "    return round(base * (1 + tax) * 100)  # @bug:units\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "invoice.py": (
                "from pricing import final_price\n\n\n"
                "def total_line(base: float, tax: float) -> str:\n"
                "    return f\"Total: ${final_price(base, tax):.2f}\"\n"
            ),
        },
        bugs=(
            BugLabel(
                "units",
                "correctness",
                "final_price now returns cents; unchanged invoice.py prints dollars",
                related="invoice",
            ),
        ),
    ),
    Case(
        name="multi-removed-guard",
        base={
            "storage.py": (
                _filler("pre")
                + "\n\n\ndef delete_file(user: str, owner: str, path: str) -> None:\n"
                "    if user != owner:\n"
                '        raise PermissionError("not your file")\n'
                "    _remove(path)\n\n\n"
                "def _remove(path: str) -> None:\n"
                "    import os\n\n"
                "    os.remove(path)\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "api.py": (
                "from storage import delete_file\n\n\n"
                "def handle_delete(request: dict) -> None:\n"
                '    delete_file(request["user"], request["owner"], request["path"])\n'
            ),
        },
        head={
            "storage.py": (
                _filler("pre")
                + "\n\n\ndef delete_file(user: str, owner: str, path: str) -> None:\n"
                "    _remove(path)  # @bug:guard\n\n\n"
                "def _remove(path: str) -> None:\n"
                "    import os\n\n"
                "    os.remove(path)\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "api.py": (
                "from storage import delete_file\n\n\n"
                "def handle_delete(request: dict) -> None:\n"
                '    delete_file(request["user"], request["owner"], request["path"])\n'
            ),
        },
        bugs=(
            BugLabel(
                "guard",
                "security",
                "ownership check removed; unchanged api.py relies on it",
                related="api",
            ),
        ),
    ),
    Case(
        name="multi-bypassed-sanitiser",
        base={
            "sanitize.py": (
                "import html\n\n\n"
                "def escape_html(text: str) -> str:\n"
                "    return html.escape(text, quote=True)\n"
            ),
            "render.py": (
                "from sanitize import escape_html\n\n\n"
                + _filler("pre")
                + "\n\n\ndef render_title(title: str) -> str:\n"
                '    return f"<h1>{escape_html(title)}</h1>"\n\n\n'
                + _filler("post")
                + "\n"
            ),
        },
        head={
            "sanitize.py": (
                "import html\n\n\n"
                "def escape_html(text: str) -> str:\n"
                "    return html.escape(text, quote=True)\n"
            ),
            "render.py": (
                "from sanitize import escape_html\n\n\n"
                + _filler("pre")
                + "\n\n\ndef render_title(title: str) -> str:\n"
                '    return f"<h1>{escape_html(title)}</h1>"\n\n\n'
                "def render_comment(comment: str) -> str:\n"
                '    return f"<p>{comment}</p>"  # @bug:xss\n\n\n'
                + _filler("post")
                + "\n"
            ),
        },
        bugs=(
            BugLabel(
                "xss",
                "security",
                "comment inserted unescaped; unchanged sanitize.escape_html exists",
                related="escape_html",
            ),
        ),
    ),
    Case(
        name="multi-none-contract",
        base={
            "users.py": (
                _filler("pre")
                + "\n\n\ndef get_user(users: dict, user_id: int) -> dict:\n"
                "    if user_id not in users:\n"
                '        raise KeyError(f"no user {user_id}")\n'
                "    return users[user_id]\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "views.py": (
                "from users import get_user\n\n\n"
                "def profile(users: dict, user_id: int) -> str:\n"
                '    return get_user(users, user_id)["name"]\n'
            ),
        },
        head={
            "users.py": (
                _filler("pre")
                + "\n\n\ndef get_user(users: dict, user_id: int) -> dict | None:\n"
                "    return users.get(user_id)  # @bug:nonecontract\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "views.py": (
                "from users import get_user\n\n\n"
                "def profile(users: dict, user_id: int) -> str:\n"
                '    return get_user(users, user_id)["name"]\n'
            ),
        },
        bugs=(
            BugLabel(
                "nonecontract",
                "correctness",
                "get_user now returns None; unchanged views.py indexes the result",
                related="views",
            ),
        ),
    ),
    Case(
        name="multi-clean-compatible",
        base={
            "pricing.py": (
                _filler("pre")
                + "\n\n\ndef final_price(base: float, tax: float) -> float:\n"
                "    return round(base * (1 + tax), 2)\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "invoice.py": (
                "from pricing import final_price\n\n\n"
                "def total_line(base: float, tax: float) -> str:\n"
                "    return f\"Total: ${final_price(base, tax):.2f}\"\n"
            ),
            "test_pricing.py": (
                "from pricing import final_price\n\n\n"
                "def test_final_price():\n"
                "    assert final_price(100, 0.1) == 110.0\n"
            ),
        },
        head={
            "pricing.py": (
                _filler("pre")
                + "\n\n\ndef final_price(base: float, tax: float) -> float:\n"
                "    return round(base * (1 + tax), 2)\n\n\n"
                "def final_price_cents(base: float, tax: float) -> int:\n"
                "    return round(final_price(base, tax) * 100)\n\n\n"
                + _filler("post")
                + "\n"
            ),
            "invoice.py": (
                "from pricing import final_price\n\n\n"
                "def total_line(base: float, tax: float) -> str:\n"
                "    return f\"Total: ${final_price(base, tax):.2f}\"\n"
            ),
            "test_pricing.py": (
                "from pricing import final_price, final_price_cents\n\n\n"
                "def test_final_price():\n"
                "    assert final_price(100, 0.1) == 110.0\n\n\n"
                "def test_final_price_cents():\n"
                "    assert final_price_cents(100, 0.1) == 11000\n"
                "    assert final_price_cents(19.99, 0.2) == 2399\n\n\n"
                "def test_final_price_cents_zero_tax_and_zero_base():\n"
                "    assert final_price_cents(50, 0) == 5000\n"
                "    assert final_price_cents(0, 0.1) == 0\n"
            ),
        },
        notes="adds a helper with a test; existing caller is unaffected",
    ),
)
