"""
Downloads the GitHub Actions logs of the build runs listed in raw_github_builds.csv,
stores them locally (gzip) and classifies why each failed build failed.

Differences from the previous version:
  * also handles the parent builds (<project>_<sha>_parent_build), not only merges;
  * uses the failed step reported by the GitHub API (e.g. "Set up JDK ...");
  * only looks at real error lines (##[error], compiler/test/dependency messages),
    so the echo of the retry action's inputs ("continue_on_error: false") is no longer
    mistaken for a compilation error;
  * keeps the raw logs on disk (GitHub deletes them after the retention period) and can
    re-classify them later without network access (--offline);
  * resumable: logs already on disk are not downloaded again.

Output: why_build_failed.csv (one line per failed run). The columns 'branch', 'fail_reason'
and 'error_message' keep the names used by afps_afns.py.

Examples:
  python3 get_errors_builds.py --execution-dir /path/to/run --repo user/builds-repo --lang java
  python3 get_errors_builds.py --execution-dir /path/to/run --repo user/builds-repo --include-success
  python3 get_errors_builds.py --execution-dir /path/to/run --offline
"""

import argparse
import bisect
import csv
import gzip
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed

csv.field_size_limit(min(sys.maxsize, 2 ** 31 - 1))

API = "https://api.github.com"
LANGS = ["java", "py", "go", "js", "rs"]

BRANCH_RE = re.compile(
    r"^mining-framework-analysis_(?P<project>.+?)_(?P<sha>[0-9a-f]{7,40})_"
    r"(?:(?P<parent>parent_build)|merge\.(?P<tool>[A-Za-z0-9_]+)\.(?P<lang>[A-Za-z]+))$"
)
TIMESTAMP_RE = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")


# --------------------------------------------------------------------------------------
# Classification rules. Order of CATEGORY_PRIORITY decides which category wins when a log
# matches several of them (e.g. a dependency error usually also produces "BUILD FAILURE").
# --------------------------------------------------------------------------------------
RULES = [
    # (category, subcategory, regex)
    ("SETUP", "java-version-invalid", r"is not valid SemVer notation for a Java version"),
    ("SETUP", "java-version-unavailable", r"Could not find satisfied version for SemVer|No matching version found for|Unable to find Java distribution"),
    ("SETUP", "pip-cache-no-requirements", r"No file in .* matched to \[\*\*/requirements\.txt"),
    ("SETUP", "action-not-resolved", r"Unable to resolve action|Can't find 'action\.yml'"),
    ("SETUP", "maven-settings-credentials", r"Unable to decrypt local Maven settings credentials"),
    ("SETUP", "android-sdk-missing", r"Can't find android\.jar|SDK location not found|Failed to find target with hash string|"
                                     r"Failed to find Build Tools revision|ANDROID_(?:HOME|SDK_ROOT) .*(?:not set|not found)"),
    ("SETUP", "go-version-file", r"go-version-file .* (not found|does not exist)|The specified go version file"),

    ("PROJECT_LAYOUT", "gradlew-missing", r"\./gradlew: (No such file or directory|Permission denied)"),
    ("PROJECT_LAYOUT", "no-pom", r"there is no POM in this directory|The goal you specified requires a project to execute but there is no POM"),
    ("PROJECT_LAYOUT", "no-test-task", r"Task 'test' not found in (?:root )?project"),
    ("PROJECT_LAYOUT", "no-cargo-toml", r"could not find `Cargo\.toml`"),
    ("PROJECT_LAYOUT", "no-package-json", r"enoent.*package\.json|Could not read package\.json"),

    ("JDK_MISMATCH", "jdk", r"invalid (?:target|source) release|release version \d+ not supported|"
                            r"Unsupported class file major version|has been compiled by a more recent version of the Java Runtime|"
                            r"UnsupportedClassVersionError|No matching toolchains found|"
                            r"Cannot find a Java installation on your machine|"
                            r"(?:Source|Target) option \d+ is no longer supported|"
                            r"Dependency requires at least JVM runtime version|"
                            r"Gradle .* requires JVM \d+ or later|requires Java \d+ or (?:later|newer)|"
                            r"Could not determine java version from|Unsupported Java\.|"
                            r"is incompatible with Java|Incompatible because this component declares|"
                            r"RequireJavaVersion|Detected JDK version \S+ .*is not in the allowed range"),

    ("DEPENDENCY", "maven", r"Could not resolve dependencies for project|Non-resolvable parent POM|"
                            r"Could not transfer artifact|Failed to read artifact descriptor|"
                            r"Could not find artifact|Plugin .* or one of its dependencies could not be resolved|"
                            r"Unresolveable build extension|Failed to collect dependencies"),
    ("DEPENDENCY", "gradle", r"Could not resolve all (?:files|dependencies|artifacts|task dependencies) for configuration|"
                             r"Could not GET 'https?://|Plugin \[id: '[^']+'.*\] was not found|"
                             r"Could not resolve [\w.\-]+:[\w.\-]+(?::[\w.\-]+)?\.?$"),
    ("DEPENDENCY", "gradle-build-cache", r"Could not load from remote cache|Failed to load cache entry .* for task"),
    ("DEPENDENCY", "python", r"ModuleNotFoundError: No module named|ERROR: Could not find a version that satisfies|"
                             r"ERROR: No matching distribution found|error: subprocess-exited-with-error|"
                             r"Failed building wheel for"),
    ("DEPENDENCY", "node", r"npm ERR! code E(?:404|RESOLVE|NOTARGET)|npm error code E(?:404|RESOLVE|NOTARGET)|"
                           r"Your lockfile needs to be updated|Couldn't find any versions for"),
    ("DEPENDENCY", "go", r"^(?!.*\.go:\d+:\d+:).*no required module provides package|go: .*: reading .*: (?:403|404|410)|"
                         r"verifying module: .*: checksum mismatch|missing go\.sum entry"),

    ("COMPILATION", "java-maven", r"(?-i:^\[ERROR\] COMPILATION ERROR)|\[ERROR\] .*\.java:\[\d+,\d+\]|"
                                  r"Failed to execute goal org\.apache\.maven\.plugins:maven-compiler-plugin"),
    ("COMPILATION", "java-gradle", r"\.java:\d+: error:|Compilation failed; see the compiler error output|"
                                   r"Execution failed for task '[^']*:compile\w*(?:Java|Kotlin|Groovy|Scala)'|"
                                   r"> Task \S*:compile\w*(?:Java|Kotlin|Groovy|Scala) FAILED|^e: (?:file://)?\S+\.kts?:"),
    ("COMPILATION", "go", r"\.go:\d+:\d+: .*(?:undefined|redeclared|imported and not used|declared and not used|"
                          r"cannot use|not enough arguments|too many arguments|syntax error|missing return|"
                          r"has no field or method|already declared|no required module provides package)|"
                          r"\[build failed\]|\[setup failed\]"),
    ("COMPILATION", "rust", r"error\[E\d{4}\]|error: could not compile|^error: expected|^error: unexpected"),
    ("COMPILATION", "python-syntax", r"\b(?:SyntaxError|IndentationError|TabError):"),
    ("COMPILATION", "js", r"Parsing error:|error TS\d+:|SyntaxError: "),

    ("LINT", "checkstyle", r"You have \d+ Checkstyle violations?|Failed to execute goal \S*maven-checkstyle-plugin|"
                           r"Execution failed for task '[^']*:checkstyle\w*'"),
    ("LINT", "format", r"The following files had format violations|Failed to execute goal \S*(?:spotless|formatter|fmt)-maven-plugin|"
                       r"Execution failed for task '[^']*:spotless\w*'|code style issues found|Run Prettier to fix"),
    ("LINT", "license-header", r"Missing header in|Too many files with unapproved license|"
                               r"Failed to execute goal \S*(?:apache-rat-plugin|license-maven-plugin)"),
    ("LINT", "static-analysis", r"Failed to execute goal \S*(?:maven-enforcer-plugin|maven-pmd-plugin|spotbugs-maven-plugin|"
                                r"forbiddenapis|japicmp-maven-plugin|revapi-maven-plugin)|PMD Failure|"
                                r"Execution failed for task '[^']*:(?:pmd|spotbugs|errorprone|forbiddenApis|japicmp|revapi)\w*'|"
                                r"\d+ problems? \(\d+ errors?"),
    ("RESOURCE", "oom-disk", r"OutOfMemoryError|Java heap space|No space left on device|"
                             r"The runner has received a shutdown signal|exit code 137"),

    ("TEST_FAILURE", "maven", r"There are test failures|There were test failures|"
                              r"Tests run: \d+, Failures: [1-9]|Tests run: \d+, Failures: \d+, Errors: [1-9]|"
                              r"Failed to execute goal org\.apache\.maven\.plugins:maven-surefire-plugin"),
    ("TEST_FAILURE", "gradle", r"There were failing tests|\d+ tests? completed, \d+ failed|"
                               r"Execution failed for task '[^']*:test'"),
    ("TEST_FAILURE", "go", r"^--- FAIL:|^FAIL\s+\S+\s+[\d.]+s"),
    ("TEST_FAILURE", "rust", r"test result: FAILED"),
    ("TEST_FAILURE", "python", r"^FAILED \S+::|=+ .*\b\d+ failed\b|^FAILED \((?:failures|errors)="),
    ("TEST_FAILURE", "js", r"Tests:\s+\d+ failed|\b\d+ failing\b"),

    ("NO_TESTS", "no-tests", r'Missing script: "test"|Error: no test specified|no tests ran|NO TESTS RAN|collected 0 items'),

    ("TIMEOUT", "timeout", r"Timeout of \d+ minutes? has elapsed|Timeout of \d+ms hit|has timed out|"
                           r"has exceeded the maximum execution time|The operation was canceled"),
]
COMPILED_RULES = [(c, s, re.compile(p, re.IGNORECASE)) for c, s, p in RULES]

# Cheap pre-filter: a line is only tested against RULES if it contains one of these (lowercase)
# substrings. Every alternative of every rule must be covered by a keyword of that rule.
RULE_KEYWORDS = {
    ('SETUP', 'java-version-invalid'): ['not valid semver'],
    ('SETUP', 'java-version-unavailable'): ['could not find satisfied version', 'no matching version found for', 'unable to find java distribution'],
    ('SETUP', 'pip-cache-no-requirements'): ['requirements.txt'],
    ('SETUP', 'action-not-resolved'): ['unable to resolve action', 'action.yml'],
    ('SETUP', 'maven-settings-credentials'): ['unable to decrypt local maven settings'],
    ('SETUP', 'android-sdk-missing'): ["android.jar", 'sdk location not found', 'failed to find target with hash string', 'failed to find build tools revision', 'android_home', 'android_sdk_root'],
    ('SETUP', 'go-version-file'): ['go-version-file', 'go version file'],
    ('PROJECT_LAYOUT', 'gradlew-missing'): ['./gradlew:'],
    ('PROJECT_LAYOUT', 'no-pom'): ['no pom in this directory', 'there is no pom'],
    ('PROJECT_LAYOUT', 'no-test-task'): ["task 'test' not found"],
    ('PROJECT_LAYOUT', 'no-cargo-toml'): ['cargo.toml`'],
    ('PROJECT_LAYOUT', 'no-package-json'): ['package.json'],
    ('JDK_MISMATCH', 'jdk'): ['release', 'class file major version', 'more recent version of the java runtime', 'unsupportedclassversionerror', 'no matching toolchains', 'cannot find a java installation', 'is no longer supported', 'jvm runtime version', 'requires jvm', 'requires java', 'could not determine java version', 'unsupported java', 'incompatible with java', 'incompatible because this component', 'requirejavaversion', 'is not in the allowed range'],
    ('DEPENDENCY', 'maven'): ['could not resolve dependencies', 'non-resolvable parent pom', 'could not transfer artifact', 'failed to read artifact descriptor', 'could not find artifact', 'or one of its dependencies could not be resolved', 'unresolveable build extension', 'failed to collect dependencies'],
    ('DEPENDENCY', 'gradle'): ['could not resolve all', "could not get '", 'was not found', 'could not resolve '],
    ('DEPENDENCY', 'gradle-build-cache'): ['could not load from remote cache', 'failed to load cache entry'],
    ('DEPENDENCY', 'python'): ['modulenotfounderror', 'could not find a version that satisfies', 'no matching distribution found', 'subprocess-exited-with-error', 'failed building wheel'],
    ('DEPENDENCY', 'node'): ['npm err!', 'npm error code', 'lockfile needs to be updated', "couldn't find any versions"],
    ('DEPENDENCY', 'go'): ['no required module provides package', ': reading ', 'checksum mismatch', 'missing go.sum entry'],
    ('COMPILATION', 'java-maven'): ['compilation error', '.java:[', 'maven-compiler-plugin'],
    ('COMPILATION', 'java-gradle'): ['.java:', 'compilation failed; see the compiler error output', 'execution failed for task', '> task', '.kt:', '.kts:'],
    ('COMPILATION', 'go'): ['undefined', 'redeclared', 'imported and not used', 'declared and not used', 'cannot use', 'not enough arguments', 'too many arguments', 'syntax error', 'missing return', 'has no field or method', 'already declared', 'no required module provides package', '[build failed]', '[setup failed]'],
    ('COMPILATION', 'rust'): ['error[e', 'could not compile', 'error: expected', 'error: unexpected'],
    ('COMPILATION', 'python-syntax'): ['syntaxerror:', 'indentationerror:', 'taberror:'],
    ('COMPILATION', 'js'): ['parsing error:', 'error ts', 'syntaxerror: '],
    ('LINT', 'checkstyle'): ['checkstyle violation', 'maven-checkstyle-plugin', ':checkstyle'],
    ('LINT', 'format'): ['format violations', 'spotless-maven-plugin', 'formatter-maven-plugin', 'fmt-maven-plugin', ':spotless', 'code style issues found', 'run prettier to fix'],
    ('LINT', 'license-header'): ['missing header in', 'unapproved license', 'apache-rat-plugin', 'license-maven-plugin'],
    ('LINT', 'static-analysis'): ['maven-enforcer-plugin', 'maven-pmd-plugin', 'spotbugs-maven-plugin', 'forbiddenapis', 'japicmp-maven-plugin', 'revapi-maven-plugin', 'pmd failure', 'execution failed for task', ' problem'],
    ('RESOURCE', 'oom-disk'): ['outofmemoryerror', 'java heap space', 'no space left on device', 'shutdown signal', 'exit code 137'],
    ('TEST_FAILURE', 'maven'): ['test failures', 'tests run:', 'maven-surefire-plugin'],
    ('TEST_FAILURE', 'gradle'): ['there were failing tests', 'completed,', 'execution failed for task'],
    ('TEST_FAILURE', 'go'): ['--- fail:', 'fail'],
    ('TEST_FAILURE', 'rust'): ['test result: failed'],
    ('TEST_FAILURE', 'python'): ['failed'],
    ('TEST_FAILURE', 'js'): ['tests:', 'failing'],
    ('NO_TESTS', 'no-tests'): ['missing script: "test"', 'no test specified', 'no tests ran', 'collected 0 items'],
    ('TIMEOUT', 'timeout'): ['timeout of', 'has timed out', 'maximum execution time', 'the operation was canceled'],
}
ALL_KEYWORDS = sorted({k for ks in RULE_KEYWORDS.values() for k in ks})

CATEGORY_PRIORITY = ["SETUP", "PROJECT_LAYOUT", "JDK_MISMATCH", "DEPENDENCY", "COMPILATION",
                     "LINT", "RESOURCE", "TEST_FAILURE", "NO_TESTS", "TIMEOUT"]

# Category -> value written in the legacy 'fail_reason' column (afps_afns.py forgives
# reasons containing "Dependency/Environment" or "Unavailable").
LEGACY_REASON = {
    "SETUP": "Dependency/Environment Error (setup)",
    "PROJECT_LAYOUT": "Dependency/Environment Error (project layout)",
    "JDK_MISMATCH": "Dependency/Environment Error (JDK version)",
    "DEPENDENCY": "Dependency/Environment Error (dependencies)",
    "RESOURCE": "Dependency/Environment Error (resources)",
    "NO_TESTS": "Dependency/Environment Error (no tests)",
    "COMPILATION": "Compilation/Syntax Error",
    "LINT": "Lint/Quality Gate",
    "TEST_FAILURE": "Semantic Failure (Tests)",
    "TIMEOUT": "Timeout",
    "UNKNOWN": "Unknown",
    "LOG_UNAVAILABLE": "Log Unavailable",
}

# Lines that only repeat the step configuration or are generic wrappers: never used as "the error".
GENERIC_ERROR_RE = re.compile(
    r"^##\[error\](?:Process completed with exit code \d+\.?|Final attempt failed\..*|"
    r"Attempt \d+ failed.*|Child_process exited with error code \d+)$"
)
SETUP_STEP_RE = re.compile(r"^(?:Set up job|Set up |Run actions/(?:setup-|checkout)|Run nick-fields/retry)", re.I)


# --------------------------------------------------------------------------------------
# Log helpers (work on the whole text with compiled regexes: logs can have millions of lines)
# --------------------------------------------------------------------------------------
TIMESTAMP_ML_RE = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?", re.M)
ECHO_START_RE = re.compile(r"^##\[group\]Run ", re.M)
ECHO_END_RE = re.compile(r"^##\[endgroup\]", re.M)
ERROR_LINE_RE = re.compile(r"^##\[error\](.*)$", re.M)


def clean_text(raw_text):
    text = TIMESTAMP_ML_RE.sub("", raw_text)
    return ANSI_RE.sub("", text).replace("\r", "")


def echo_intervals(text):
    """Character ranges of the echo of a step's inputs/script: from '##[group]Run ...' to the next
    '##[endgroup]'. That text is configuration (e.g. 'continue_on_error: false'), not output."""
    ends = [m.start() for m in ECHO_END_RE.finditer(text)]
    intervals, j = [], 0
    for m in ECHO_START_RE.finditer(text):
        s = m.start()
        while j < len(ends) and ends[j] < s:
            j += 1
        e = ends[j] if j < len(ends) else len(text)
        if intervals and s < intervals[-1][1]:
            continue
        intervals.append((s, e))
    return intervals


def in_intervals(pos, starts, intervals):
    k = bisect.bisect_right(starts, pos) - 1
    return k >= 0 and intervals[k][0] <= pos < intervals[k][1]


def line_at(text, pos):
    s = text.rfind("\n", 0, pos) + 1
    e = text.find("\n", pos)
    return text[s:] if e == -1 else text[s:e]


def context_around(text, pos, before=15, after=25):
    s = pos
    for _ in range(before + 1):
        s = text.rfind("\n", 0, s)
        if s <= 0:
            s = -1
            break
    e = pos
    for _ in range(after):
        n = text.find("\n", e + 1)
        if n == -1:
            e = len(text)
            break
        e = n
    return text[s + 1:e]


def classify_log(raw_text, failed_step=""):
    text = clean_text(raw_text)
    intervals = echo_intervals(text)
    starts = [a for a, _ in intervals]

    # candidate lines: those containing at least one keyword (str.find runs in C)
    low = text.lower()
    candidates = set()
    for kw in ALL_KEYWORDS:
        pos = low.find(kw)
        while pos != -1:
            line_start = low.rfind("\n", 0, pos) + 1
            candidates.add(line_start)
            nl = low.find("\n", pos)
            if nl == -1:
                break
            pos = low.find(kw, nl + 1)

    first_hit = {}                     # category -> (pos, subcategory)
    for line_start in sorted(candidates):
        if in_intervals(line_start, starts, intervals):
            continue
        line_end = text.find("\n", line_start)
        line = text[line_start:] if line_end == -1 else text[line_start:line_end]
        for cat, sub, rx in COMPILED_RULES:
            if rx.search(line):
                if cat not in first_hit:
                    first_hit[cat] = (line_start, sub)
                break

    error_lines = []
    for m in ERROR_LINE_RE.finditer(text):
        line = "##[error]" + m.group(1)
        if not GENERIC_ERROR_RE.match(line.strip()):
            error_lines.append(m.group(1).strip())
            if len(error_lines) >= 200:
                break

    category, subcategory, key_pos = "UNKNOWN", "", None
    for cat in CATEGORY_PRIORITY:
        if cat in first_hit:
            category = cat
            key_pos, subcategory = first_hit[cat]
            break

    # Java projects without pom.xml/build.gradle at the root (Ant, custom builds, JDK sources...) fall
    # back to "javac every .java file without a classpath", which practically never compiles.
    if failed_step.strip().lower() == "compile java file":
        category, subcategory = "PROJECT_LAYOUT", "no-maven-gradle (javac fallback)"
        if key_pos is None:
            m = re.search(r"\.java:\d+: error:", text)
            key_pos = m.start() if m else None

    # A failure inside a setup step is an environment problem even if no rule matched.
    if category == "UNKNOWN" and failed_step and SETUP_STEP_RE.match(failed_step) \
            and not failed_step.lower().startswith("run nick-fields/retry"):
        category, subcategory = "SETUP", "setup-step-failed"

    if key_pos is not None:
        key_error = line_at(text, key_pos).replace("##[error]", "").strip()
        snippet = context_around(text, key_pos)
    else:
        key_error = error_lines[0] if error_lines else ""
        m = re.search(r"^\* What went wrong:\n(.+)\n(?:> )?(.*)", text, re.M)
        if m:
            key_error = (m.group(1).strip() + " " + m.group(2).strip()).strip()
        else:
            m = re.search(r"^\[ERROR\] (Failed to execute goal .*)$", text, re.M)
            if m:
                key_error = m.group(1)
        tail_start = len(text)
        for _ in range(80):
            tail_start = text.rfind("\n", 0, tail_start)
            if tail_start <= 0:
                tail_start = 0
                break
        tail = [l for l in text[tail_start:].split("\n")
                if l.strip() and not l.startswith(("Post job cleanup", "##[group]Post", "[command]/usr/bin/git"))]
        snippet = "\n".join(tail[-60:])

    seen, uniq = set(), []
    for e in error_lines:
        k = re.sub(r"\d+", "N", e)
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    return category, subcategory, key_error[:500], " || ".join(uniq[:10])[:3000], snippet


# --------------------------------------------------------------------------------------
# GitHub API
# --------------------------------------------------------------------------------------
class GitHub:
    def __init__(self, token, repo, timeout=60, max_attempts=6):
        import requests  # imported here so --offline works without the package
        self.requests = requests
        self.repo = repo
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        self._lock = threading.Lock()
        self._pause_until = 0.0

    def _wait_global_pause(self):
        while True:
            with self._lock:
                wait = self._pause_until - time.time()
            if wait <= 0:
                return
            time.sleep(min(wait, 30))

    def get(self, url, **kw):
        last = None
        for attempt in range(1, self.max_attempts + 1):
            self._wait_global_pause()
            try:
                r = self.requests.get(url, headers=self.headers, timeout=self.timeout, **kw)
            except (self.requests.exceptions.Timeout, self.requests.exceptions.ConnectionError) as e:
                last = f"{type(e).__name__}: {e}"
                time.sleep(min(60, 5 * attempt))
                continue

            if r.status_code in (403, 429) and ("rate limit" in r.text.lower() or r.headers.get("Retry-After")):
                reset = r.headers.get("X-RateLimit-Reset")
                retry_after = r.headers.get("Retry-After")
                if retry_after:
                    pause = int(retry_after) + 1
                elif reset:
                    pause = max(5, int(reset) - int(time.time()) + 5)
                else:
                    pause = 60
                with self._lock:
                    new_until = time.time() + pause
                    announce = new_until > self._pause_until + 5
                    self._pause_until = max(self._pause_until, new_until)
                if announce:
                    resume = time.strftime("%H:%M:%S", time.localtime(self._pause_until))
                    print(f"  [rate limit] GitHub API limit reached; waiting {pause // 60} min "
                          f"(resumes at {resume}). Nothing is lost, just wait.", flush=True)
                last = f"HTTP {r.status_code} rate limit"
                continue
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(min(60, 5 * attempt))
                continue
            return r
        raise RuntimeError(f"giving up after {self.max_attempts} attempts ({last})")

    def jobs(self, run_id):
        r = self.get(f"{API}/repos/{self.repo}/actions/runs/{run_id}/jobs", params={"per_page": 100})
        if r.status_code != 200:
            raise RuntimeError(f"jobs: HTTP {r.status_code} {r.text[:200]}")
        return r.json().get("jobs", [])

    def job_log(self, job_id):
        r = self.get(f"{API}/repos/{self.repo}/actions/jobs/{job_id}/logs")
        if r.status_code == 200:
            return r.content.decode("utf-8", errors="replace")
        if r.status_code in (404, 410):
            raise FileNotFoundError(f"log not available (HTTP {r.status_code}; expired or deleted)")
        raise RuntimeError(f"log: HTTP {r.status_code} {r.text[:200]}")


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
def load_env_file():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env.local")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                if line.strip() and not line.startswith("#") and "=" in line:
                    k, v = line.strip().split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


def latest_execution_folder(base_path):
    folders = [os.path.join(base_path, d) for d in os.listdir(base_path) if os.path.isdir(os.path.join(base_path, d))]
    if not folders:
        raise FileNotFoundError(f"No execution folder found in {base_path}")
    return max(folders, key=os.path.getmtime)


def read_builds(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def is_failed(conclusion):
    return conclusion not in ("success", "skipped", "neutral", "")


def build_targets(rows, langs, include_parents, include_success):
    """Parse branch names and decide which runs to process."""
    parsed = []
    project_langs = defaultdict(set)
    for r in rows:
        m = BRANCH_RE.match(r.get("head_branch", ""))
        if not m:
            continue
        d = m.groupdict()
        item = {
            "run_id": r["run_id"], "branch": r["head_branch"], "conclusion": (r.get("conclusion") or "").lower(),
            "project": d["project"], "sha": d["sha"],
            "kind": "parent" if d["parent"] else "merge",
            "tool": d["tool"] or "", "lang": (d["lang"] or "").lower(),
        }
        if item["kind"] == "merge":
            project_langs[item["project"]].add(item["lang"])
        parsed.append(item)

    targets = []
    for it in parsed:
        if it["kind"] == "parent":
            if not include_parents:
                continue
            it["lang"] = "|".join(sorted(project_langs.get(it["project"], {"?"})))
        if langs and not (set(it["lang"].split("|")) & langs):
            continue
        if not is_failed(it["conclusion"]) and not include_success:
            continue
        targets.append(it)
    return targets


def log_path_for(logs_dir, run_id, job_id=None):
    name = f"{run_id}.log.gz" if job_id is None else f"{run_id}_{job_id}.log.gz"
    return os.path.join(logs_dir, name)


def fetch_and_store(gh, target, logs_dir):
    """Returns (log_text, failed_step, log_file) for the run; downloads only when needed."""
    meta_file = os.path.join(logs_dir, f"{target['run_id']}.meta")
    log_file = log_path_for(logs_dir, target["run_id"])
    if os.path.exists(log_file) and os.path.exists(meta_file):
        with open(meta_file, encoding="utf-8") as f:
            failed_step = f.read().strip()
        with gzip.open(log_file, "rt", encoding="utf-8", errors="replace") as f:
            return f.read(), failed_step, log_file

    if gh is None:
        raise FileNotFoundError("log not downloaded yet (offline mode)")

    jobs = gh.jobs(target["run_id"])
    texts, failed_step = [], ""
    for job in jobs:
        for step in job.get("steps", []) or []:
            if step.get("conclusion") == "failure" and not failed_step:
                failed_step = step.get("name", "")
        texts.append(f"===== JOB {job.get('name')} ({job.get('conclusion')}) =====\n" + gh.job_log(job["id"]))
    text = "\n".join(texts)

    tmp = log_file + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as f:
        f.write(text)
    os.replace(tmp, log_file)
    with open(meta_file, "w", encoding="utf-8") as f:
        f.write(failed_step)
    return text, failed_step, log_file


def main():
    load_env_file()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--execution-dir", help="execution folder (default: most recent folder in ../executions)")
    ap.add_argument("--builds-file", help="default: <execution-dir>/raw_github_builds.csv")
    ap.add_argument("--output", help="default: <execution-dir>/why_build_failed.csv")
    ap.add_argument("--logs-dir", help="where raw logs are stored (default: <execution-dir>/build_logs)")
    ap.add_argument("--repo", default=os.getenv("GITHUB_REPOSITORY"), help="builds repository (owner/name); default: GITHUB_REPOSITORY")
    ap.add_argument("--lang", action="append", choices=LANGS, help="only these languages (repeatable); default: all")
    ap.add_argument("--no-parents", action="store_true", help="skip *_parent_build runs")
    ap.add_argument("--include-success", action="store_true", help="also download logs of successful runs (archive only)")
    ap.add_argument("--offline", action="store_true", help="do not call GitHub; classify only logs already on disk")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    exec_dir = args.execution_dir or latest_execution_folder(os.path.join(here, "..", "executions"))
    builds_file = args.builds_file or os.path.join(exec_dir, "raw_github_builds.csv")
    output = args.output or os.path.join(exec_dir, "why_build_failed.csv")
    logs_dir = args.logs_dir or os.path.join(exec_dir, "build_logs")
    os.makedirs(logs_dir, exist_ok=True)

    gh = None
    if not args.offline:
        token = os.getenv("GITHUB_ACCESS_KEY")
        if not token:
            sys.exit("GITHUB_ACCESS_KEY not found (set it in ../.env.local or in the environment).")
        if not args.repo or args.repo == "username/repositoryname":
            sys.exit("Builds repository unknown: use --repo owner/name.")
        gh = GitHub(token, args.repo.strip())

    targets = build_targets(read_builds(builds_file), set(args.lang or []), not args.no_parents, args.include_success)
    print(f"Execution dir : {exec_dir}")
    print(f"Builds file   : {builds_file}")
    print(f"Logs dir      : {logs_dir}")
    print(f"Repository    : {args.repo if gh else '(offline)'}")
    print(f"Runs selected : {len(targets)} "
          f"({sum(is_failed(t['conclusion']) for t in targets)} failed, "
          f"{sum(t['kind'] == 'parent' for t in targets)} parent builds)\n")

    results, done, lock = [], [0], threading.Lock()
    started = time.time()

    def work(t):
        row = {
            "run_id": t["run_id"], "kind": t["kind"], "project_original": t["project"], "commit": t["sha"],
            "tool": t["tool"], "lang": t["lang"], "branch": t["branch"], "conclusion": t["conclusion"],
            "failed_step": "", "category": "", "subcategory": "", "fail_reason": "",
            "key_error": "", "error_lines": "", "log_file": "", "error_message": "",
        }
        try:
            text, failed_step, log_file = fetch_and_store(gh, t, logs_dir)
            row["failed_step"], row["log_file"] = failed_step, os.path.relpath(log_file, exec_dir)
            if is_failed(t["conclusion"]):
                cat, sub, key, errs, snippet = classify_log(text, failed_step)
                row.update(category=cat, subcategory=sub, key_error=key, error_lines=errs, error_message=snippet)
        except FileNotFoundError as e:
            row.update(category="LOG_UNAVAILABLE", error_message=str(e))
        except Exception as e:  # keep going; the run can be retried later (resumable)
            row.update(category="LOG_UNAVAILABLE", error_message=f"{type(e).__name__}: {e}")
        row["fail_reason"] = LEGACY_REASON.get(row["category"], "") if row["category"] else ""
        with lock:
            done[0] += 1
            n, total = done[0], len(targets)
            if n % 25 == 0 or n == total:
                elapsed = time.time() - started
                eta = elapsed / n * (total - n)
                print(f"[{n}/{total}] {100 * n / total:5.1f}% | elapsed {elapsed / 60:5.1f} min | "
                      f"~{eta / 60:5.1f} min left (not counting API-limit pauses)", flush=True)
        return row

    workers = 1 if args.offline else max(1, args.workers)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for fut in as_completed([ex.submit(work, t) for t in targets]):
            results.append(fut.result())

    failed = [r for r in results if is_failed(r["conclusion"])]
    failed.sort(key=lambda r: (r["lang"], r["project_original"], r["commit"], r["kind"], r["tool"]))
    fields = ["run_id", "kind", "project_original", "commit", "tool", "lang", "branch", "conclusion",
              "failed_step", "category", "subcategory", "fail_reason", "key_error", "error_lines",
              "log_file", "error_message"]
    with open(output, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(failed)

    print(f"\nSaved {len(failed)} failed runs to {output}")
    unavailable = [r for r in results if r["category"] == "LOG_UNAVAILABLE"]
    if unavailable:
        print(f"{len(unavailable)} runs without log (run again later to retry; already downloaded logs are reused). Examples:")
        for r in unavailable[:5]:
            print(f"   {r['run_id']}: {r['error_message'][:150]}")

    print("\nFailures by kind and category:")
    by = Counter((r["kind"], r["category"]) for r in failed)
    for kind in ("parent", "merge"):
        total = sum(v for (k, _), v in by.items() if k == kind)
        if not total:
            continue
        print(f"  {kind} ({total})")
        for (k, cat), v in sorted(by.items(), key=lambda x: -x[1]):
            if k == kind:
                print(f"     {cat:16} {v:5}  ({100 * v / total:.0f}%)")


if __name__ == "__main__":
    main()
