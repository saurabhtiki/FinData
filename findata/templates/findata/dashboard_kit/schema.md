{% autoescape off %}# Data of the workspace “{{ workspace }}”{% if version %} ({{ version }}){% endif %}

These are the tables your dashboard's SQL can read, as FinData shows them after the workspace's steps.
Read a table by its name in double quotes, e.g. `FROM "{{ tables.0 }}"`, and put every column name in double quotes.

```
{{ schema }}
```
{% if notes %}
## Notes from the people who use this workspace

{{ notes }}
{% endif %}
## Sample rows

{% for path in samples %}- `{{ path }}`
{% endfor %}
Each file has up to {{ sample_rows }} rows, so you can see what the values look like. The dashboard itself always gets the real, current rows.
{% if fake %}
**FAKE data:** these tables have no rows yet: {{ fake|join:", " }}. Their `.FAKE.csv` files hold made-up rows, built from the column types. They are only there so you can lay the page out. The real numbers appear the first time the dashboard is opened in FinData after data is loaded.
{% endif %}{% endautoescape %}
