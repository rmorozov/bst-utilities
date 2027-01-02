# bst-source-grep

## Contract

Search the combined, staged sources cached by BuildStream for a target and its
selected dependencies. The cache tree must already exist: fetching individual
plugin mirrors alone is insufficient. Run `bst source fetch --deps all TARGET`
first. No checkout per element is needed.

Requires Python 3.10+ and BuildStream >=2.8,<3 in the same environment. The tool
uses private BuildStream APIs. CI exercises 2.8.0 and the latest available 2.x;
future releases are not guaranteed compatible merely by satisfying the version
range. If an interface it needs is gone, it stops with exit status 2 and names it. On Linux, both modes require `bubblewrap` (`bwrap`) and `buildbox-casd`
(the daemon is normally bundled with the BuildStream wheel). Content search
requires `rg`. The FUSE backend (`--backend fuse`, or content globs only rg can
evaluate, see below) additionally requires `buildbox-fuse`, a usable `/dev/fuse`,
and `fusermount3`/`fusermount`. BuildStream's CAS daemon still runs in CAS-direct
mode; “CAS-direct” means no FUSE mount, not no daemon.

```sh
bst-source-grep TARGET PATTERN [options]
bst-source-grep TARGET --find GLOB [options]
bst-source-grep --all-elements PATTERN [options]
bst-source-grep -ar PATTERN [options]        # also every subproject element
```

`--all-elements` replaces TARGET with every element file under the toplevel
project's element path (`.bst` staging directories skipped), the list BuildStream
uses when a project sets no default targets; `defaults: targets` is not consulted.
`--deps` still applies to each of them, so the default `all` also searches the
subproject elements they depend on, and `none` searches only the project's own
recipes. A link element stands for its target. Junction elements, and links to
them, are left out, and are dropped before `--fetch-sources` fetches anything: their sources are a
whole subproject, whose used elements are reached as dependencies. It combines with `--all-options`, `--fetch-sources` and the other
options.

`--include-subprojects` (only with `--all-elements`) also adds every element file of
each junctioned subproject, at any depth, named `junction.bst:element.bst`, so
recipes no one depends on inside a subproject are searched too. Every junction
in the element path is loaded for this, including unused ones; fetching a missing
one needs `--fetch-subprojects` (or `--fetch-sources`). A subproject that cannot
load is reported on stderr, the rest is still searched, and the exit status is 2.
The same holds for any listed recipe that fails to load, for example one with a
missing dependency, with or without `--include-subprojects`.
Subproject elements are loaded with the subproject's own option values as the
junction sets them; `--all-options` varies only the toplevel project's options.

Listing the targets reads recipe files with BuildStream's loader only (one pass
per subproject); elements and their sources are instantiated once, by the load
that is searched, and `--fetch-sources` fetches from that same load. Recipes can
fail at either step: while being read (YAML, a missing dependency) or when their
element is instantiated (an unknown plugin kind, invalid configuration). Either
way the failing batch is split in halves until the broken recipes are found and
reported, so a few bad recipes cost a few extra passes, not one per recipe.

| Option | Behavior |
| --- | --- |
| `-a / --all-elements` | Search every element in the project's element path instead of TARGET (see above). |
| `-r / --include-subprojects` | With `--all-elements`, also search every element of every junctioned subproject (see above). |
| `--report-broken FILE` | Also write every failed element, subproject, fetch or option set as JSON Lines to FILE (see below). |
| `--deps none/build/run/all` | BuildStream selection semantics; default all. Build selection excludes the target. |
| `--backend auto/cas/fuse` | Auto searches CAS directly (filenames and content), and uses FUSE + rg only for content globs CAS cannot evaluate exactly (see [content search](#content-search-from-cas-blobs)); CAS refuses those globs; FUSE always mounts. |
| `-C / --directory DIR`, `-o / --option KEY VALUE` | Select the project directory and project options used when fetching/building; repeat options, last value wins. |
| `--all-options`, `--max-option-sets N` | Search the union of sources reached under every combination of the toplevel project's options (see below); `-o` pins an option. Refuses more than N sets (default 64). |
| `--list-options`, `--options-template` | Print the toplevel project's options (type, default, values, how a search uses them) or an `--options-file` template, then exit. No target is needed. |
| `--options-file FILE` | `name: value` pins an option; `name: [a, b]` limits `--all-options` to those values. `-o` overrides the file. |
| `--fetch-sources` | Fetch the selected sources into the local cache before searching, for every option set with `--all-options` (network; implies `--fetch-subprojects`). Never tracks. |
| `--unlisted-options keep/vary` | With `--options-file`, options the file does not list keep their configured value (default `keep`), or `--all-options` tries every value of them (`vary`). |
| `--config FILE` | BuildStream user configuration, including cache location and project overrides. |
| `--glob GLOB`, `--exclude GLOB` | Repeatable file filters. Filename includes are ORed; excludes always win and also match ancestors. |
| `-i`, `-F`, `-n`, `-l` | Ignore case, literal content pattern, show line numbers, filenames with content matches. `-i` also applies to the find pattern. |
| `--binary-files skip/text` | Default skip; text mode searches binary contents through rg. |
| `--json` | JSON Lines: file records or match records containing element, recipe, path and optionally origin. |
| `--origin` | Best-effort source metadata; overlapping sources can be ambiguous. Files inside a git submodule add its path and URL (see [submodules](#git-submodules)). |
| `--gitreview auto/always/never` | Supplement Gerrit origins from cached `.gitreview`; auto only when metadata has no usable Gerrit project. |
| `--gitreview-nearest` | Use nearest ancestor `.gitreview`; otherwise use the repository root (the tree root, or the file's submodule root). Works with both backends. |
| `--strip-junctions` / `--unique-recipes` | Remove junction prefixes and deduplicate identical recipe/path records. Can collapse distinct junction instances. |
| `--fetch-subprojects` | Explicitly allow fetching missing junction sources required to load the project. Default is refuse with a diagnostic. |
| `-j / --jobs N` | rg threads for CAS content search; trees mounted and searched concurrently with FUSE. Default min(4, CPUs). With FUSE, `1` streams each tree's output as rg produces it. |
| `--stats`, `--traceback` | Diagnostics to stderr. Stats include per-phase load, mount, search and cleanup time, peak mounts, search jobs, buildbox-fuse/rg process counts, files and distinct blobs searched from CAS, and unstaged submodules. With FUSE and more than one job, phase times are summed across trees and can exceed the total. |

Globs support `*`, `?`, `**` as a whole path component, character classes and
brace alternatives such as `*.{c,h}`. A pattern with no slash matches the basename
at any depth; slash patterns match the entire relative path, and a leading `/`
anchors a name at the source root. `--glob '!x'` is an exclude, and an exclude
ending in `/` matches directories only. Write `[*]` or `[{]` for a literal special
character. In filename search, any glob outside this subset (backslash escapes,
nested or empty braces, malformed classes, `a**/x`) is refused with exit status 2
instead of being read as something else. Quote globs in the shell. Filename search only emits regular
files, including hidden files, excluding `.git` entries and symlinks. Content
filters follow ripgrep's glob rules (see [content search](#content-search-from-cas-blobs)). `-F`, `-n`, `-l` and `--binary-files` affect content search.

Text output is `element:path:text` (with `-n`, `element:path:line:text`) or
`element:path` for file results. Origins add the source id before the path.
Use JSON output when names contain newlines or colons. Non-UTF-8 names/content
are escaped in JSON when supplied by rg; plain text can replace invalid bytes.
Content globs are evaluated relative to each source-tree root. Each distinct
mounted tree gets one rg process so the requested root remains correct and
ripgrep can prune excluded paths. Normal searches retain no output deduplication
set; `--strip-junctions` retains compact path/line/text keys because display names
can collide; identical lines collapse, different lines at the same position do not. Source attribution is a heuristic, not proof of which overlapping source wrote
a file.

| Exit code | Meaning |
| --- | --- |
| 0 | At least one match and no search errors |
| 1 | No matches, including an entirely sourceless selection |
| 2 | Error or incomplete search, even if some matches were emitted |
| 130 | Interrupted |
| 141 | Output pipe closed by a reader (e.g. `head`); quiet exit after cleanup |

`--report-broken FILE` writes what failed during the run to FILE (replaced
atomically when the run ends, whatever its exit status, including an interrupt
or a reader closing stdout early), one JSON object per line, next to the usual
stderr diagnostics. A destination that is a directory or another non-regular
file, or whose directory is missing or not writable, fails with status 2 before
searching; if the report still cannot be written at the end, the previous file is
left untouched and the run exits 2 instead of 0 or 1. Records are grouped by failure; each
lists the effective toplevel option values of every option set it occurred in:

```json
{"stage": "read", "element": "foo.bst", "error": "foo.bst [line 4 column 9]: only supported for arm64", "reason": "user-assertion", "option_sets": [{"arch": "x86_64"}, {"arch": "riscv64"}]}
```

| `stage` | Failure |
| --- | --- |
| `read` | The recipe could not be read: YAML, a missing file or dependency, a `(!)` assertion |
| `load` | The element could not be instantiated: unknown plugin kind, configuration, undefined variable |
| `subproject` | A junction's subproject could not be loaded (`--include-subprojects`) |
| `submodule` | A submodule in `.gitmodules` was not staged; `reason` is `submodule-empty` or `submodule-missing` (see [submodules](#git-submodules)) |
| `fetch` | Its sources could not be fetched (`--fetch-sources`) |
| `cache` | Sources are not fully cached or their refs are unresolved; `reason` is `uncached`, `unresolved` or `missing-blobs`. Not repeated for an element whose `fetch` failed |
| `search` | A cached tree could not be read or searched; `element` is null when one rg run covered several trees |
| `option-set` | The whole option set failed to load or was declared unsupported; `element` is null |

`reason` is BuildStream's error reason in lower case (e.g. `missing-file`,
`user-assertion`, `unresolved-variable`, `plugin-not-found`) or null. `read`,
`load` and `subproject` records come from `--all-elements` searches, where a
failing recipe is skipped instead of failing the run; with TARGET such an error
still fails the whole run. Elements that load but whose sources are not cached
or have no ref are reported on stderr only. `submodule` records come from any
search and do not change the exit status.

## Searching every option set

Project options change which sources a target reaches. `(?)` conditionals can
replace or extend an element's `sources`, add or replace `depends` (so whole
elements enter or leave the tree), and an option with `variable:` is expanded
into source configuration such as a path or URL. Options never propagate into
junctioned subprojects implicitly, but a junction's `config: options:` can
forward a parent option value (`'%{arch}'`) or set one conditionally.
`project.refs` can also be conditional. A search with the default or `-o`
options therefore misses sources that other configurations use.

`--all-options` reads the option declarations in the toplevel `project.conf` and
loads the target once per combination, each as the toplevel project of one
BuildStream session. Junction-forwarded options follow each combination; options
a subproject declares but its junction does not set stay at their defaults.

| Type | Enumerated values |
| --- | --- |
| `bool` | `false`, `true` |
| `enum`, `arch`, `os` | Every listed value (foreign architectures load without building) |
| `flags` | Every subset. BuildStream cannot parse an empty flags value from the command line, so the empty set is applied as a user-configuration override for that load |
| `element-mask` | Not enumerated (its values are every `.bst` file); held at the configured value |

Options pinned with `-o` are held. Enumerated values override user-configuration
option values. Declarations reached through `(@)` includes of the project's own
files, at the top level or inside `options:` and nested to any depth, are read as
BuildStream's first loading pass composes them, so they are listed and enumerated
like ones written in `project.conf`. A file included from a junction
(`sub.bst:include/options.yml`) needs that subproject loaded first; a note names
each such include, and after loading a note names each option it declared, held
at its configured value (pin it with `-o`). The project-default combination is
loaded first when every default is a listed value.

The product of value counts (2^N for N flags) must not exceed `--max-option-sets`
(default 64); it is computed before any value is enumerated, and otherwise the run
fails before loading and names each option's count, so you can pin some with
`-o`. After each load the resolved values are compared with the planned set; a
mismatch is reported as a load failure for that set. Cache checks are shared, so a
tree reached by several combinations, even a single new one, is checked and searched
once.

Raising the cap is not free: every combination is a full BuildStream load of the
target's graph, so time grows linearly with the number of sets. On a 500-element
test project each set took about 2.8 s; 128 sets took about six minutes, and two
billion would take about 180 years. After the first set a note estimates the time
left, refreshed at most every 30 seconds. Memory stays roughly flat: each set's
element graph is released once its trees are recorded (128 sets peaked at 212 MB
on that project), except that `--origin` keeps the first graph to reach each
element and tree. Sets are generated one at a time, and only the trees and their
`option_sets` attribution lists are kept.

`--fetch-sources` fetches the selected sources into the local cache for each
combination before loading it, as `bst -o … source fetch --deps …` would, and
implies `--fetch-subprojects`. It uses the network and is never implied. Sources
are never tracked: refs can differ between combinations, so tracking each one would
rewrite the same project files in turn.
A source that cannot be fetched (a stale URL, a missing ref target) does not stop
the search: every other fetch still runs, each failure is reported as
`ERROR: could not fetch sources of NAME: …`, that element is reported as not
cached, the rest is searched, and the exit status is 2. This matters most with
`--all-elements`, which fetches recipes no target depends on.

### Narrowing long option lists

Pinning every option with `-o` does not scale, and pinning loses the sources the
other values reach. Instead, list or template the options and edit a file:

```sh
bst-source-grep --list-options
bst-source-grep --options-template > search-options.yml
$EDITOR search-options.yml
bst-source-grep TARGET PATTERN --all-options --options-file search-options.yml
```

The template has an `options:` mapping with every option commented out, each
under a comment giving its type, default and values. The example line lists every
value (`# arch: [x86_64, aarch64, riscv64]`); uncomment it and delete the values
you do not need. In the file:

| Entry | Meaning |
| --- | --- |
| `name: value` | Pin to one value; not enumerated or shown in `option_sets` |
| `name: [v1, v2]` | `--all-options` enumerates only these values (shown in `option_sets`) |
| `flags: [a, b]` or `'a,b'` | Pin a flags or element-mask option to that set (`[]` is the empty set) |
| `flags: [[a], [a, b], []]` | `--all-options` enumerates only these sets |

With a file, `--all-options` varies only the options the file lists; the others
(commented out in the template) keep their configured value, and a note names
them. `--unlisted-options vary` enumerates every value of them instead, so a file
can narrow a few options while the rest still vary.

`-o KEY VALUE` overrides the file for that option. Without `--all-options`, a
one-value list is a pin and a longer list is an error. `--list-options` also
reads `-o` and `--options-file` and shows how many values each option
contributes, so you can see the product before running a search. `--options-template
--options-file FILE` writes that file's pins and value lists back as active entries,
so a template can be regenerated without losing choices. Values that are not plain
words are written as double-quoted YAML strings. When the cap is
exceeded, the error points to these options. Values are validated against
`project.conf`; unknown names or values fail before loading.

A combination rejected by a project `(!)` assertion is skipped with a `NOTE` and
counted in `--stats`. Any other load failure, and every uncached or unresolved
tree, is reported with its option set (`[options: arch=aarch64 debug=true]`) and
makes the exit status 2. Fetch each combination you want covered, e.g.
`bst -o arch aarch64 source fetch --deps all TARGET`, or pass `--fetch-sources`.

Text output is unchanged; one record is printed per element and tree, however
many combinations reached it. JSON records add `option_sets`, the list of
enumerated `{option: value}` sets that reached that element's tree, in load
order. The same element name can therefore appear in several records when its
sources differ between combinations. With `--strip-junctions`, JSON records are
only collapsed when their option sets are equal too, so no set loses attribution;
text output collapses as before.

## Content search from CAS blobs

A cached source tree is a catalogue: CAS Directory records name every file and
point at a content-addressed blob. By default content search reads that
catalogue directly, applies `--glob`/`--exclude` to the logical paths, and runs
rg over the blobs those paths name, without mounting anything. Each distinct blob
is searched once per run, however many files, trees, junction instances or
`--all-options` sets contain it, and a match is reported at every path that holds
it. Consecutive trees are grouped until about 20,000 new blobs gather, and one rg
searches each group (with `--jobs` threads) while the next group is read. Match
lines are written to a temporary spool file one record at a time and replayed from
it record by record for every path that holds the blob, so memory does not grow
with the number of matches in a file; an interrupt or closed output stops and
reaps every rg still running. Empty files are not searched (they cannot match).

rg skips binary files it finds while walking a directory but searches binary
files named on its command line, so blobs are given to it as a directory of
symlinks it walks with `--follow` (in `/dev/shm` when writable): binary files,
`--binary-files` and `-i/-F/-l/-n` behave as with FUSE.

A file is binary, and skipped, when its first 64 KB contain a NUL byte. In a larger
file with a NUL byte further on, such as GNU `.info` manuals, matches are reported
up to the first matching line that itself contains one. rg alone does not decide
this the same way on every run: it reads in chunks whose size depends on the files
the same thread read before. The tool therefore gives files over 64 KB to a second
rg with `--mmap`, whose rule is fixed; the FUSE backend uses `--mmap` for all files.

Output is grouped per tree
in tree order, files in CAS order (sorted files, then subdirectories); FUSE emits
a tree's files in rg's walk order. Output of each group appears once its rg run
finishes, not line by line.

The filters are evaluated by this tool for the glob subset described above, with
results equal to rg's (tests compare both on generated globs). A few forms need rg's
own matcher: backslash escapes, `**` inside a component (`a**/*.c`), nested or
empty braces, a class with characters other than letters, digits, spaces and
`_.*?{}[+@=%#~`, malformed classes such as `[abc` that rg rejects, a negated class
after other characters (`a[!b]`, which rg lets match `/`), a leading `./`, a
trailing `/` in `--glob`, or a plain `--glob` after a negated one, where rg's last
match wins. `auto` uses FUSE for them and `--backend cas` refuses them.
`--backend fuse` restores the previous behavior for any search.

## Incomplete caches

Before a search, casd confirms that every directory record of each selected tree is
present; an element that lacks one is reported as not cached and the exit status is
2. File contents are checked only when a search reads them:

- A filename search reads none, so it can list a file whose contents are missing
  from the cache.
- A content search reports the element and path of each missing file it needed,
  prints the other matches and exits with status 2. Files its filters skip are not
  checked.
- `--backend fuse`, `--fetch-sources` and a configured remote cache check every
  file up front.

A search therefore no longer marks every file it selects as recently used in casd.
With a cache quota, casd can evict files that are only searched, never built, sooner
than before. Use `bst source fetch` to confirm or restore complete sources.

## Git submodules

A source plugin that checks out submodules stages their files into the same
cached tree as the superproject (buildstream-plugins `git` does by default,
recursively), so they are searched like any other file. The superproject's
`.gitmodules` is staged with them. Every search reads the root `.gitmodules` of
each tree (one Directory record for a tree without one), and the `.gitmodules` of
every staged submodule, to find two things:

- A submodule whose directory is empty or missing in the cache was not staged:
  `checkout-submodules: false` or `checkout: false` on that submodule, a plugin
  without submodule support (bst-plugins-experimental `git_repo` without a
  `git_module` source for that path), or a submodule listed in `.gitmodules` but
  never added. Each is reported as `WARNING: ELEMENT: submodule PATH (URL) is
  declared in .gitmodules but its directory is empty in the cached sources, so its
  files are not searched`, counted as `unstaged submodules` in `--stats` and
  recorded with stage `submodule` by `--report-broken`. The exit status is
  unchanged, since leaving a submodule out is often deliberate. Searching such a
  submodule would need its git mirror, which this tool does not read.
- With `--origin`, a file inside a staged submodule gets
  `"submodule": {"path": ..., "url": ...}` for the innermost one, with the URL as
  `.gitmodules` writes it (possibly relative). Its `.gitreview` is the submodule's
  own (at its root, or the nearest one below it with `--gitreview-nearest`), never
  the superproject's, and the source's `gerrit_project` is not applied to it. The
  submodule's commit is not in the cached tree and is not reported.

`url` and `ref` of buildstream-plugins `git` sources are read from the plugin's
mirror, so they are no longer null.

## Cache and mounts

The path index defaults to `~/.cache/bst-source-grep/path-index`. It stores one
JSON string per line, keyed by tree digest and format version. Concurrent writers
use distinct temporary files and atomic replacement. Missing CAS objects during
index construction never publish a partial index. An existing index records the
paths from its successful construction; it does not validate every content blob
on a cache hit. Corrupt indexes produce an error; rebuild with
`--rebuild-path-cache` or bypass with `--no-path-cache`. Old `.paths` files from
the attached prototype are ignored and can be removed manually.

FUSE mounts (only `--backend fuse` and globs that need it) default to `~/.cache/bst-source-grep/mounts`. Each run creates its own
mount directory, so another search cannot unmount it while it is being read.
Each unique source tree is mounted, searched with one rg, then unmounted: the
buildbox-fuse process is reaped and mount/log paths removed. Up to `--jobs` trees
do this concurrently; each rg writes to a temporary spool file and the main thread
emits trees in their original order, so output is identical to `--jobs 1`. A tree
is unmounted as soon as its rg finishes (with `--origin`, after its output is
emitted, because `.gitreview` lookups read the mount). A run therefore holds at
most `--jobs` owned mounts (one more with `--origin`), and spool space is bounded by the output of about
`--jobs` + 1 trees. `--jobs 1`, or a search with a single tree, uses the serial
streaming path, so output starts as soon as rg produces it and needs no spool. Mount readiness is polled
from 1 ms with exponential backoff up to 50 ms, so a quick buildbox-fuse start is
not rounded up to a fixed poll interval.
`--keep-mounts` retains this run's mounts (so every searched tree stays mounted
until exit); `--force-unmount` overrides that flag.
Retained mounts are not reused by later searches. Failed mount attempts may leave
empty directories/logs for diagnosis. Unmount failures report the retained path.

`--cas-dir`, `--mount-dir`, `--buildbox-fuse` and `--digest-function` allow
explicit backend configuration. A `--cas-dir` without a CAS is an error. The tool discovers bundled FUSE executables
and supports `BUILDBOX_FUSE` as an environment override. Cleanup attempts every owned mount and reaps its process even when an unmount
or directory removal fails. Search processes spool
stderr to a temporary file while stdout is streamed; diagnostics are bounded
when reported. Interruptions and closed pipes stop queued trees, terminate/reap
every running rg (SIGKILL after a 2 s grace if SIGTERM is ignored) and wait for
workers before mount cleanup.

Filename searches without a warm path index read the CAS Directory records
directly (sorted files, then sorted subdirectories, as BuildStream lists them),
so memory does not grow with the number of trees. While loading, each unique
source tree's cache completeness check (casd `FetchTree`) runs once, concurrently,
instead of serially per element. The checks are gRPC futures awaited on the
main thread; an interrupt cancels every one still in flight.

## Validation and next steps

Regression tests cover filters, source-key initialization, callback/options
wiring, regular-file CAS traversal, best-effort origins, cache concurrency,
closed pipes, subprocess failures, deduplication state and cleanup failures.
CI requires CAS and real FUSE integration against BuildStream 2.8.0 and latest
2.x: slash globs, `-l`, conditional sources, unresolved refs, non-UTF-8 metadata,
error counters and closed content-output pipes. Restricted local environments
may skip daemon tests; CI checks FUSE prerequisites and does not accept that skip.

## Benchmarks

`python scripts/bench_source_grep.py [--scale tiny|default] [--repeats N]` builds
offline fixtures (many small files, a few large files, many unique trees, many
elements sharing one tree) in a temporary directory, fetches them with the real
`bst`, and reports median (min-max) per scenario: interpreter startup, project
load, mount, search, cleanup, remaining BuildStream/casd time, tool and process-tree
peak RSS, results, peak mounts and rg processes. `--json-out FILE` keeps raw runs.
Content scenarios are skipped without `/dev/fuse` and `rg`. Each "fresh index" run
rebuilds the tool's path index; it does not drop OS or BuildStream caches.

`--project DIR --target ELEMENT [--config FILE]` benchmarks an existing project
whose sources are already fetched instead (find with fresh, warm and no index, a
rare file name, a no-match full content scan, `-l`, and `-n` fan-out). It never
fetches. `--allow-partial` accepts exit status 2 when the only cause is uncached or
unresolved elements, so a partly fetched project still yields numbers; the table
shows the uncached count. The manual `Benchmark freedesktop-sdk` workflow
(`.github/workflows/bench-fdsdk.yml`) fetches a pinned freedesktop-sdk on a GitHub
runner and runs this mode. It runs only when started by hand (Actions tab or
API, on any branch), because a run takes about 45 minutes.

Content search from CAS blobs (BSG-035), on a synthetic cache of 160 tar-sourced
trees with 400,000 files (130,000 distinct blobs; trees come in families of four
sharing 90% of their files, as versions or option sets do; BuildStream 2.8.1,
4 CPUs), median of three warm runs, then one after dropping the page cache:

| Search | CAS blobs | FUSE |
| --- | --- | --- |
| no-match scan `-F` | 2.8 s (cold 4.3 s) | 8.1 s (cold 10.1 s) |
| `-l` matching every file | 2.9 s (cold 4.6 s) | 8.7 s (cold 9.7 s) |
| `-n --glob '*.h'` | 2.1 s (cold 3.4 s) | 4.3 s (cold 5.7 s) |

Peak tool RSS rose from 64 MiB to 117-132 MiB (the set of searched blob hashes and
one group of paths). On the default benchmark fixture 300 unique three-file trees
took 1.1 s instead of 2.1 s (one rg instead of 300 mounts). Finding filenames
with a warm index took 1.3 s on the 400k-file cache before and after the
`.gitmodules` check (BSG-036).

On 300 unique three-file trees (BuildStream 2.8.0, 4 CPUs), scoped mounts with
backoff polling took the content search from 20.0 s (15.4 s of it mounting) to
5.1 s, with one live mount instead of 300.

On freedesktop-sdk `sdk.bst` (615 elements, 468 trees, 4-CPU GitHub runner) the
medians were: find with a warm index 32 s (24 s of it project load), without one
63-68 s at 1.64 GiB peak RSS, and a no-match content scan 326 s (282 s search,
13 s releases). After BSG-013, BSG-021 and BSG-024: find with a warm index
24 s, without one 28 s at 120 MiB, and the same scan 239 s with `--jobs 4`
(374 s with `--jobs 1`). Before
direct searches stopped verifying file blobs, load took 17.5-20 s, of which 1.4 s was
project load and the rest casd verifying the ~600k file blobs of 468 trees. Checking
only directory records takes 2.3 s of a 3.4 s load
([December 2026 run](https://github.com/rmorozov/bst-utilities/actions/runs/51978913842)), against 15.9 s of cache checks
for FUSE in the same run. The first search after a fetch is slower: checking
directories from a cold page cache took 20 s.

See [the performance proposals](source-grep-performance.md) for measured search workloads
and the next end-to-end comparison. See [the task registry](tasks/README.md) for next steps, including
benchmarking, module boundaries, bounded mounts and improved diagnostics.

## Implementation layout

See [the development guide](source-grep-development.md) for module boundaries,
resource ownership and validation. The public command and module entry point
remain unchanged.
