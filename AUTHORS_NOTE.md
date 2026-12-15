# Author's note

LLMs wake up from every conversation knowing nothing. Six months of
debugging, decisions and dead ends — and the next session starts from zero. I
have watched my own agents repeat experiments they had already failed,
contradict decisions they themselves had made, and argue with facts they
"knew" last week.

The first fix was mechanical: give the model more context. I built PagedKV,
which kept gigabytes of project history on disk and injected it into the
prompt. The model could recite anything from that disk. It still failed. A
list of facts is not understanding — the facts had no relationships, no order,
no record of which one replaced which. More context did not make the agent
wiser.

The second fix was structural, and it is k-rag. Memory should not be a pile of
text retrieved by similarity. It should be a record of what happened:
decisions with their reasons, findings with their evidence, changes that mark
what they replaced, dates attached to everything. An agent that asks *"what
did we decide in September, and why did it change?"* should get a verifiable
answer, not a plausible paragraph.

That is what this project is: giving an agent a past it can reason about —
not a bigger context window.

k-rag is the current form of a longer effort that includes KV-cache
experiments, legal knowledge graphs and Turkish-language search models. It is
not finished; the audit published in this repository says exactly what is
verified and what is not.

— **Selim Keskin**, December 2026
