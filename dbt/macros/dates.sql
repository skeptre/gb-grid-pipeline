{# Today's date in the UK, where settlement days are defined. #}
{% macro uk_today() -%}
    (now() at time zone 'Europe/London')::date
{%- endmacro %}

{# The UK local date of a timestamptz column. #}
{% macro uk_date(column) -%}
    (({{ column }}) at time zone 'Europe/London')::date
{%- endmacro %}

{#
  Number of half-hour settlement periods in UK local day `day_column`:
  46 when the clocks go forward, 50 when they go back, 48 otherwise.
  The length of the local day, in UTC, divided by 30 minutes.
#}
{% macro expected_periods(day_column) -%}
    (extract(epoch from (
        (({{ day_column }}) + 1)::timestamp at time zone 'Europe/London'
        - ({{ day_column }})::timestamp at time zone 'Europe/London'
    )) / 1800)::int
{%- endmacro %}

{# First day the period-count check looks at. #}
{% macro period_check_start() -%}
    {%- if var('period_check_start') -%}
        '{{ var("period_check_start") }}'::date
    {%- else -%}
        ({{ uk_today() }} - 8)
    {%- endif -%}
{%- endmacro %}

{# First day the big-gap check looks at: the last var('large_gap_check_days')
   finished UK days. When period_check_start is set (CI, tests) it wins. #}
{% macro large_gap_check_start() -%}
    {%- if var('period_check_start') -%}
        '{{ var("period_check_start") }}'::date
    {%- else -%}
        ({{ uk_today() }} - {{ var('large_gap_check_days') }})
    {%- endif -%}
{%- endmacro %}
