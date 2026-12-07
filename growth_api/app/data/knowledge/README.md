# Knowledge base for the content AI

Every content prompt (posts, carousels, video scripts, comparison pages, emails) receives the
sections of these files that are most relevant to its topic and channel. This is retrieval, not
model training: editing a file changes the next draft, with no retraining and no lag.

Format: each `## ` heading starts one section. Optional lines directly under the heading:

    tags: words that should pull this section in (comma separated)
    channels: x, reddit, ...      (the section is ALWAYS included for these channels)
    always: true                  (included in every content prompt)

Sources and dates are noted per section. Regulations and platform policies change: review
regulation.md and platforms.md at least quarterly. Extra entries can also be added from the
app (Setup → AI knowledge) without a deploy.
