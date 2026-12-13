{#
  The rows of `relation` that are new since this model last ran, keeping
  only the latest version of each key.

  "New" means a bronze id above the highest one already in this model.
  Bronze ids only go up, so a newer version always has a higher id. Runs
  never overlap (the workflow allows one at a time), so no id can appear
  late below the highest one already seen.

  Used with incremental_strategy='delete+insert' and unique_key = key: the
  old version of a key is deleted and the new one inserted.
#}
{% macro latest_version(relation, key) -%}
    select *
    from (
        select
            b.*,
            row_number() over (partition by {{ key | join(', ') }} order by b.id desc) as version_rank
        from {{ relation }} as b
        {% if is_incremental() %}
        where b.id > (select coalesce(max(_bronze_id), 0) from {{ this }})
        {% endif %}
    ) as ranked
    where version_rank = 1
{%- endmacro %}
