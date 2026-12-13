{#
  Use the schema name as written (silver, gold, ...). dbt's default would
  prefix it with the target schema, giving names like analytics_silver.
#}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {%- if custom_schema_name is none -%}
        {{ target.schema }}
    {%- else -%}
        {{ custom_schema_name | trim }}
    {%- endif -%}
{%- endmacro %}
