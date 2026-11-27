# C6 fixtures — expected outcome

Input pages already carry core's C4 CSP meta as the first child of `<head>`. `theme` ∈ {light, dark}.
TRUE = `(min-width: 0px)`, FALSE = `(max-width: 0px)`.

| Fixture | Dark-capable | theme=light | theme=dark |
|---|---|---|---|
| A-media-query | yes | `(prefers-color-scheme: dark)`→FALSE; `not (PREFERS-COLOR-SCHEME :  dark)`→`not FALSE`; `(prefers-color-scheme: light), print`→`TRUE, print`; meta `light` | dark→TRUE, `not TRUE`, light→FALSE; meta `dark`. Renders light text, card #1d1d1d |
| B-light-dark | yes | `color-scheme: light dark`→`color-scheme: light`; meta `light`; white page | →`color-scheme: dark`; meta `dark`; #111 page, #eee text |
| C-no-dark | no | meta `light` inserted, nothing else changes | identical to theme=light (effective light); frame background white |
| D-mixed | yes | existing `<meta name="color-scheme" content="light dark">` removed, one meta `light` inserted after CSP; `<style media=…>` → FALSE; `only light` untouched; inline `dark light`→`light`; the `<p>` text unchanged | meta `dark`; `<style media>` → TRUE; `only light` untouched (author forced light on :root); inline → `dark`; `<p>` text unchanged |

In every case the CSP meta stays the first child of `<head>` and the new color-scheme meta comes directly after it.
