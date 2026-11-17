"""Labeled sample changes: seeded bugs plus clean controls.

In ``head`` files a line ending in ``# @bug:<id>`` marks a line of that bug. The
harness records the line numbers and strips the marker before committing, so the
reviewers never see the label.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BugLabel:
    id: str
    category: str  # security | correctness | tests
    description: str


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
            )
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
            )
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
                "    ordered = sorted(xs)\n"
                "    mid = len(ordered) // 2\n"
                "    if len(ordered) % 2:\n"
                "        return ordered[mid]\n"
                "    return (ordered[mid - 1] + ordered[mid]) / 2\n"
            ),
            "test_stats.py": (
                "from stats import mean, median\n\n\n"
                "def test_mean():\n"
                "    assert mean([1, 2, 3]) == 2\n\n\n"
                "def test_median_odd():\n"
                "    assert median([3, 1, 2]) == 2\n\n\n"
                "def test_median_even():\n"
                "    assert median([4, 1, 3, 2]) == 2.5\n"
            ),
        },
        notes="correct new function with tests for both branches",
    ),
)
