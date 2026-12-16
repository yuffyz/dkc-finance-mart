"""Shared stylesheet for the HTML reports.

One system across the reporting suite so an A/R page and an A/P page read as the
same document family. Severity colours are deliberately separate from the accent,
so a rating never looks like branding.

Three theme states are handled: the bare `:root` carries the complete light
palette, `prefers-color-scheme: dark` guarded by `:not([data-theme="light"])`
covers the unstamped default, and `[data-theme="dark"]` covers an explicit
choice. Every colour is defined on bare `:root` first — a token that only exists
inside a media block renders one theme's text on the other theme's ground.
"""

from __future__ import annotations

CSS = """
:root {
  --ground:#F6F7F4; --surface:#FFFFFF; --surface-2:#EEF1EC;
  --ink:#1A1F1C; --ink-dim:#5C6660; --ink-faint:#8B9490;
  --rule:#DDE2DA; --rule-strong:#C4CCC1;
  --accent:#1F6F5C;
  --critical:#B3261E; --high:#9A5B00; --watch:#3F5F91;
  --neutral:#5A6B62; --credit:#5F4590;
  --critical-wash:#FBEDEB; --high-wash:#FBF3E6; --watch-wash:#EDF1F8;
  --neutral-wash:#EDF1EE; --credit-wash:#F2EEF9;
  --shadow:0 1px 2px rgba(26,31,28,.06), 0 4px 12px rgba(26,31,28,.04);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --ground:#14171A; --surface:#1C2024; --surface-2:#23282C;
    --ink:#E8EBE7; --ink-dim:#9AA5A0; --ink-faint:#6E7A74;
    --rule:#2C3237; --rule-strong:#3C444A;
    --accent:#4FBF9F;
    --critical:#FF8377; --high:#E9A94E; --watch:#8FB2E0;
    --neutral:#8FA096; --credit:#B39BE8;
    --critical-wash:#2C1815; --high-wash:#2A2113; --watch-wash:#161F2C;
    --neutral-wash:#1B2220; --credit-wash:#211A2E;
    --shadow:0 1px 2px rgba(0,0,0,.4), 0 4px 14px rgba(0,0,0,.28);
  }
}
:root[data-theme="dark"] {
  --ground:#14171A; --surface:#1C2024; --surface-2:#23282C;
  --ink:#E8EBE7; --ink-dim:#9AA5A0; --ink-faint:#6E7A74;
  --rule:#2C3237; --rule-strong:#3C444A;
  --accent:#4FBF9F;
  --critical:#FF8377; --high:#E9A94E; --watch:#8FB2E0;
  --neutral:#8FA096; --credit:#B39BE8;
  --critical-wash:#2C1815; --high-wash:#2A2113; --watch-wash:#161F2C;
  --neutral-wash:#1B2220; --credit-wash:#211A2E;
  --shadow:0 1px 2px rgba(0,0,0,.4), 0 4px 14px rgba(0,0,0,.28);
}

*,*::before,*::after{box-sizing:border-box}
body{
  margin:0; background:var(--ground); color:var(--ink);
  font:16px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif;
  -webkit-font-smoothing:antialiased;
}
.wrap{max-width:74rem;margin:0 auto;padding:3.5rem 1.5rem 5rem;
      display:flex;flex-direction:column;gap:3rem}
h1,h2,h3{font-family:ui-serif,Georgia,"Iowan Old Style",serif;
         font-weight:600;text-wrap:balance;margin:0}
h1{font-size:2.1rem;letter-spacing:-.015em;line-height:1.15}
h2{font-size:1.3rem;letter-spacing:-.01em}
h3{font-size:1.02rem}
p{margin:0;max-width:64ch}
.num{font-family:ui-monospace,"SF Mono",Menlo,monospace;
     font-variant-numeric:tabular-nums}
.eyebrow{font-size:.72rem;text-transform:uppercase;letter-spacing:.11em;
         font-weight:600;color:var(--ink-faint)}

header{display:flex;flex-direction:column;gap:.6rem;
       border-bottom:2px solid var(--rule-strong);padding-bottom:1.5rem}
header .sub{color:var(--ink-dim);font-size:.95rem}
.badge{display:inline-flex;align-items:center;gap:.45rem;align-self:flex-start;
       background:var(--high-wash);color:var(--high);border:1px solid currentColor;
       border-radius:2px;padding:.3rem .6rem;font-size:.76rem;font-weight:600;
       letter-spacing:.03em;text-transform:uppercase}
.badge.info{background:var(--watch-wash);color:var(--watch)}

.band{display:grid;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));
      gap:1px;background:var(--rule);border:1px solid var(--rule);
      border-radius:3px;overflow:hidden}
.stat{background:var(--surface);padding:1.1rem 1.2rem;
      display:flex;flex-direction:column;gap:.3rem}
.stat .v{font-size:1.5rem;font-weight:600;letter-spacing:-.02em}
.stat .m{font-size:.78rem;color:var(--ink-dim)}
.stat.flag .v{color:var(--critical)}

.method{background:var(--surface);border:1px solid var(--rule);border-radius:3px;
        padding:1.4rem 1.5rem;display:flex;flex-direction:column;gap:1rem}
.matrix{width:100%;border-collapse:collapse;font-size:.82rem}
.matrix th,.matrix td{border:1px solid var(--rule);padding:.45rem .6rem;text-align:center}
.matrix th{background:var(--surface-2);font-weight:600;color:var(--ink-dim);
           font-size:.74rem;text-transform:uppercase;letter-spacing:.06em}
.matrix td.axis{background:var(--surface-2);font-weight:600;text-align:left}
.chip{display:inline-block;padding:.12rem .45rem;border-radius:2px;
      font-size:.72rem;font-weight:600;letter-spacing:.02em}
.chip.critical{background:var(--critical-wash);color:var(--critical)}
.chip.high{background:var(--high-wash);color:var(--high)}
.chip.watch{background:var(--watch-wash);color:var(--watch)}
.chip.current{background:var(--neutral-wash);color:var(--neutral)}
.chip.credit{background:var(--credit-wash);color:var(--credit)}

.account{background:var(--surface);border:1px solid var(--rule);
         border-left:4px solid var(--neutral);border-radius:3px;
         box-shadow:var(--shadow);overflow:hidden}
.account.critical{border-left-color:var(--critical)}
.account.high{border-left-color:var(--high)}
.account.watch{border-left-color:var(--watch)}
.account.credit{border-left-color:var(--credit)}
.acct-head{display:flex;flex-wrap:wrap;align-items:baseline;gap:.5rem 1rem;
           padding:1rem 1.25rem;border-bottom:1px solid var(--rule)}
.acct-head .name{font-family:ui-serif,Georgia,serif;font-size:1.06rem;
                 font-weight:600;flex:1 1 18rem}
.acct-head .amt{font-size:1.2rem;font-weight:600;letter-spacing:-.02em}
.facts{display:flex;flex-wrap:wrap;gap:.15rem 1.6rem;padding:.7rem 1.25rem;
       background:var(--surface-2);font-size:.8rem;color:var(--ink-dim)}
.facts b{color:var(--ink);font-weight:600}
.buckets{display:flex;flex-wrap:wrap;gap:.4rem;padding:.8rem 1.25rem 0}
.bk{font-size:.74rem;border:1px solid var(--rule-strong);border-radius:2px;
    padding:.2rem .5rem;color:var(--ink-dim)}
.bk b{color:var(--ink)}
.bk.hot{border-color:var(--critical);color:var(--critical)}
.bk.hot b{color:var(--critical)}
ul.actions{margin:0;padding:.9rem 1.25rem 1.15rem 2.6rem;
           display:flex;flex-direction:column;gap:.5rem}
ul.actions li{font-size:.9rem}
ul.actions li::marker{color:var(--accent)}

.scroll{overflow-x:auto;border:1px solid var(--rule);border-radius:3px}
table.tail{width:100%;border-collapse:collapse;font-size:.84rem;min-width:34rem}
table.tail th,table.tail td{padding:.5rem .8rem;border-bottom:1px solid var(--rule);
                            text-align:right;white-space:nowrap}
table.tail th{background:var(--surface-2);font-size:.72rem;text-transform:uppercase;
              letter-spacing:.06em;color:var(--ink-dim);font-weight:600;
              position:sticky;top:0}
table.tail th:first-child,table.tail td:first-child{text-align:left}
table.tail tbody tr:last-child td{border-bottom:0}
table.tail tbody tr:nth-child(odd) td{background:var(--surface)}
table.tail tbody tr:nth-child(even) td{background:var(--ground)}
table.tail tfoot td{background:var(--surface-2);font-weight:600;
                    border-top:2px solid var(--rule-strong)}

footer{border-top:1px solid var(--rule);padding-top:1.25rem;
       color:var(--ink-faint);font-size:.8rem;display:flex;
       flex-direction:column;gap:.4rem}
a{color:var(--accent)}
a:focus-visible,summary:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""
