Migrations only add. They run on every start, so each statement must be safe to run twice.

State which tables change, how many rows they may hold, which locks the statement takes and for how long, and how to go back. Add constraints as not valid first when existing rows might break them. An index must name the query it serves. Never drop, rename or rewrite data; write the plan and ask a person.

For a slow query: show the query, the likely plan problem, the change and how to measure it. You have no database access from here, so mark an unmeasured effect as expected, not observed.
