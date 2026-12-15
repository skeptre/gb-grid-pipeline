{#
  The latest version of each key in `relation` (a bronze table).

  "Latest" means the version fetched last: the highest fetched_at, and for
  the same fetched_at the highest id. It is NOT the highest id: an old
  response can be loaded later (a replay) and gets a higher id, but it must
  not replace a value that was fetched more recently.

  Incremental runs only look at keys that have a bronze row with an id above
  the highest `_bronze_id` already in this model. Runs never overlap (the
  workflow allows one at a time), so no new row can appear below that id.
  For each such key the newest version is found with a lookup on the key's
  index, so the run reads a few pages, not the whole bronze table.

  The highest id is read here, at compile time, and written into the SQL as
  a number. With a subquery in its place PostgreSQL guesses that a third of
  the table matches, and once the table has been rewritten (V004 did that)
  it reads all of it. The tests check this with EXPLAIN.

  A full refresh, and the first run, rank every version of every key.

  Used with incremental_strategy='delete+insert' and unique_key = key: the
  old version of a key is deleted and the new one inserted.
#}
{% macro latest_version(relation, key) -%}
    {%- if execute and is_incremental() -%}
    {%- set high_water = run_query(
            'select coalesce(max(_bronze_id), 0) from ' ~ this
        ).columns[0].values()[0] | int -%}
    with new_keys as (
        select distinct {{ key | join(', ') }}
        from {{ relation }}
        where id > {{ high_water }}
    )
    select v.*
    from new_keys as k
    cross join lateral (
        select b.*
        from {{ relation }} as b
        where {% for column in key %}b.{{ column }} = k.{{ column }}{{ ' and ' if not loop.last }}{% endfor %}
        order by b.fetched_at desc, b.id desc
        limit 1
    ) as v
    {%- else -%}
    select *
    from (
        select
            b.*,
            row_number() over (
                partition by {{ key | join(', ') }}
                order by b.fetched_at desc, b.id desc
            ) as version_rank
        from {{ relation }} as b
    ) as ranked
    where version_rank = 1
    {%- endif -%}
{%- endmacro %}
