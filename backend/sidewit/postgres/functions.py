"""The functions and operators that Sidewit knows, by the names PostgreSQL resolves: its checks
can tell what they do to values and types. validation/functions.py refuses all others."""

AGGREGATES = frozenset(
    """
avg count max min sum array_agg json_agg jsonb_agg string_agg bool_and bool_or every
stddev stddev_pop stddev_samp variance var_pop var_samp percentile_cont percentile_disc
""".split()
)
# By how many arguments they take, in all of their forms in PostgreSQL 14 to 18; None: any
# number more. What follows WITHIN GROUP does not count.
_BY_ARGUMENTS: dict[tuple[int, int | None], str] = {
    (0, 0): "row_number now clock_timestamp statement_timestamp transaction_timestamp timeofday",
    (0, 2): "random",
    (0, None): """
rank dense_rank percent_rank cume_dist
json_array json_build_array json_build_object jsonb_build_array jsonb_build_object
""",
    (1, 1): """
avg count max min sum array_agg json_agg jsonb_agg bool_and bool_or every
stddev stddev_pop stddev_samp variance var_pop var_samp percentile_cont percentile_disc
ntile first_value last_value
abs acos asin atan ceil ceiling exp floor ln log10 sign sqrt
lower upper initcap char_length character_length bit_length octet_length reverse md5
cardinality date uuid
json_array_elements json_array_length json_each json_typeof to_json
jsonb_array_elements jsonb_array_length jsonb_each jsonb_typeof to_jsonb
""",
    (1, 2): "round trunc log length trim btrim ltrim rtrim to_timestamp age",
    (1, 3): "lag lead",
    (1, None): "coalesce greatest least concat unnest",
    (2, 2): """
string_agg nth_value nullif atan2 power pow left right strpos position starts_with
encode decode array_length extract date_part to_char
""",
    (2, 3): "substring substr regexp_like array_position array_to_string date_trunc",
    (2, 4): "generate_series",
    (2, None): "concat_ws json_extract_path json_extract_path_text",
    (3, 3): "replace split_part translate make_date",
    (3, 6): "regexp_replace",
    (6, 7): "make_timestamptz",
}
ARGUMENTS = {name: numbers for numbers, names in _BY_ARGUMENTS.items() for name in names.split()}
POSTGRES_FUNCTIONS = frozenset(ARGUMENTS)
TRIMS = {"LEADING": "ltrim", "TRAILING": "rtrim"}  # what TRIM calls; without a side, btrim

POSTGIS = frozenset(
    """
st_area st_astext st_asewkt st_asbinary st_asgeojson st_centroid st_contains
st_coveredby st_covers st_crosses st_distance st_distancesphere st_distancespheroid
st_dwithin st_envelope st_equals st_geometrytype st_geomfromtext st_geomfromewkt
st_geomfromgeojson st_intersects st_isempty st_isvalid st_length st_makeenvelope
st_makeline st_makepoint st_point st_setsrid st_srid st_transform st_touches
st_within st_x st_y st_z
""".split()
)

# PostgreSQL's operators, except those SQLGlot does not read (`<<|`) or reads as something else
# (`!!` as NOT NOT, `^@` as a power).
OPERATORS = frozenset(
    """
= <> != < > <= >=
+ - * / % ^ |/ ||/ & | # ~ << >>
|| ~* !~ !~* ~~ ~~* !~~ !~~*
-> ->> #> #>> #- @> <@ ? ?| ?& @? @@
&& -|- &< &> <->
""".split()
)
