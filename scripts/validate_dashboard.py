#!/usr/bin/env python3
"""LookML Dashboard Validator

Validates LookML dashboard files (*.dashboard.lookml) against fatal rendering
and compiler constraints.

Omit stylistic constraints — only checks conditions expected to break rendering.
"""

import sys
import os
import argparse
import re
import yaml

MODERN2026_SUPPORTED = {
    'looker_column',
    'looker_bar',
    'looker_line',
    'looker_area',
    'looker_scatter',
    'looker_waterfall',
    'looker_boxplot',
    'looker_histogram',
    'looker_bullet',
    'looker_grid',
    'table',
    'looker_funnel',
    'looker_timeline',
    'looker_wordcloud',
    'looker_pie',
    'looker_donut_multiples',
}

MODERN2026_UNSUPPORTED = {
    'single_value',
    'looker_single_record',
    'single_record',
    'looker_google_map',
    'looker_geo_choropleth',
    'looker_geo_coordinates',
    'text',
    'group',
}

VALID_COMPARISON_ROWS = {'first', 'second', 'last', 'total'}
VALID_SERIES_TYPES = {'column', 'bar', 'line', 'area', 'scatter'}
PREFERRED_SLUG_RE = re.compile(r"^[A-Za-z0-9]{22}$")
LEGACY_YES_NO_RE = re.compile(
    r"^\s*(modern2026|crossfilter_enabled|show_comparison|comparison_reverse_colors|"
    r"title_hidden|allow_multiple_values|required|show_view_names|show_row_numbers|"
    r"transpose|truncate_text|enable_conditional_formatting|stacking_enabled)\s*:\s*(yes|no)\s*$",
    re.MULTILINE | re.IGNORECASE,
)


def _split_unquoted_semicolons(fmt):
    """Split an Excel value_format string on ';' outside double quotes."""
    sections = []
    current = []
    in_quotes = False
    for ch in fmt:
        if ch == '"':
            in_quotes = not in_quotes
        if ch == ';' and not in_quotes:
            sections.append(''.join(current))
            current = []
        else:
            current.append(ch)
    sections.append(''.join(current))
    return sections


def _count_condition_brackets(fmt):
    """Count Excel conditional brackets like [>=1000] outside double quotes."""
    stripped = re.sub(r'"[^"]*"', '', fmt)
    return len(re.findall(r'\[(?:<=|>=|<|>|=)[^\]]+\]', stripped))


def validate_dashboard_dict(dash, filepath):
    errors = []
    dash_name = dash.get('dashboard') or dash.get('title') or 'unnamed_dashboard'

    # Check top-level dashboard ID
    dash_id = dash.get('dashboard')
    if not dash_id:
        errors.append(
            f"[{dash_name}] Missing required top-level 'dashboard: <snake_case_id>'. "
            "Looker API POST /api/4.0/dashboards/lookml fails with HTTP 422 'dashboard is required' without it."
        )
    elif '.' in str(dash_id) or ' ' in str(dash_id):
        errors.append(
            f"[{dash_name}] Top-level 'dashboard: {dash_id}' must be snake_case/slug-safe (no spaces or periods)."
        )

    # Check top-level slug vs preferred_slug
    if 'slug' in dash:
        errors.append(
            f"[{dash_name}] Top-level 'slug:' is invalid in LookML dashboards and causes HTTP 422 on import. "
            "Remove 'slug:' and set 'preferred_slug:' instead."
        )
    preferred_slug = dash.get('preferred_slug')
    if preferred_slug and not PREFERRED_SLUG_RE.match(str(preferred_slug)):
        errors.append(
            f"[{dash_name}] Invalid 'preferred_slug: {preferred_slug}'. "
            "Looker API 4.0 enforces /^[A-Za-z0-9]{22}$/ on POST /api/4.0/dashboards/lookml. "
            "Must be exactly 22 alphanumeric characters (no hyphens or underscores), or omit preferred_slug to auto-generate a valid slug."
        )
    
    # 1. Check declared tabs
    declared_tabs = set()
    if 'tabs' in dash and isinstance(dash['tabs'], list):
        for tab in dash['tabs']:
            if isinstance(tab, dict) and 'name' in tab:
                declared_tabs.add(tab['name'])

    # 2. Check filters for fatal period (.) in name, collect declared filter names, and check vis_filter rules
    declared_filters = set()
    vis_filters = set()
    vis_filter_bind_counts = {}
    if 'filters' in dash and isinstance(dash['filters'], list):
        for f in dash['filters']:
            if isinstance(f, dict):
                fname = f.get('name', '')
                if fname:
                    declared_filters.add(str(fname))
                if '.' in str(fname):
                    errors.append(
                        f"[{dash_name}] Filter name '{fname}' contains a period ('.'). "
                        "Looker LookML compiler crashes on periods in filter names."
                    )
                if f.get('vis_filter') is True:
                    if fname:
                        vis_filters.add(str(fname))
                        vis_filter_bind_counts[str(fname)] = 0
                    if f.get('required') is True:
                        errors.append(
                            f"[{dash_name}] Tile-scoped filter '{fname}' has 'vis_filter: true' and 'required: true'. "
                            "Looker requires 'required: false' (or omitted) for vis_filter."
                        )
                    if f.get('listens_to_filters'):
                        errors.append(
                            f"[{dash_name}] Tile-scoped filter '{fname}' has 'vis_filter: true' and non-empty 'listens_to_filters'. "
                            "A vis_filter cannot cascade from parent filters ('listens_to_filters' must be [] or omitted)."
                        )
                    ui_cfg = f.get('ui_config')
                    if isinstance(ui_cfg, dict) and ui_cfg.get('display') not in (None, 'popover'):
                        errors.append(
                            f"[{dash_name}] Tile-scoped filter '{fname}' has 'vis_filter: true' with 'ui_config.display: {ui_cfg.get('display')}'. "
                            "Looker requires 'ui_config.display: popover' for vis_filter."
                        )

    # 3. Check elements
    elements = dash.get('elements', [])
    if not isinstance(elements, list):
        errors.append(f"[{dash_name}] 'elements' must be a list of element objects.")
        return errors

    distinct_explores = set()
    is_granular = (dash.get('layout_granularity') == 'granular' or dash.get('col_width') == 15)
    max_cols = 72 if is_granular else 24
    group_header_rows = 2 if is_granular else 1

    group_defs = {}
    group_children = {}
    for idx, elem in enumerate(elements):
        if isinstance(elem, dict) and elem.get('type') == 'group':
            gname = elem.get('name')
            if gname:
                group_defs[str(gname)] = elem

    for idx, elem in enumerate(elements):
        if not isinstance(elem, dict):
            continue
        ename = elem.get('name') or elem.get('title') or f"element_{idx}"
        etype = elem.get('type')

        # Track Dashboard Tile Group membership & forbid nested groups
        parent_group = elem.get('group')
        if parent_group is not None:
            pg_str = str(parent_group)
            if etype == 'group':
                errors.append(
                    f"[{dash_name} -> {ename}] Nested 'type: group' inside group '{pg_str}' is forbidden by Looker."
                )
            elif pg_str not in group_defs:
                errors.append(
                    f"[{dash_name} -> {ename}] References undeclared 'group: {pg_str}' (no matching 'type: group' element)."
                )
            else:
                group_children.setdefault(pg_str, []).append((ename, elem))

        if elem.get('model') and elem.get('explore'):
            distinct_explores.add((str(elem['model']), str(elem['explore'])))

        # Check fatal period (.) in element name
        if elem.get('name') and '.' in str(elem['name']):
            errors.append(
                f"[{dash_name} -> {ename}] Element name '{elem['name']}' contains a period ('.'). "
                "Looker LookML compiler crashes on periods in element names."
            )

        # Check grid layout geometry
        for g_key in ('row', 'col', 'width', 'height'):
            g_val = elem.get(g_key)
            if g_val is None or not isinstance(g_val, int) or g_val < 0:
                errors.append(
                    f"[{dash_name} -> {ename}] Missing or invalid '{g_key}: {g_val}'. "
                    "Every element must specify non-negative integer row, col, width, and height."
                )
        col = elem.get('col')
        width = elem.get('width')
        if isinstance(col, int) and isinstance(width, int):
            if width <= 0 or col + width > max_cols:
                errors.append(
                    f"[{dash_name} -> {ename}] Invalid {max_cols}-column geometry: col={col}, width={width} "
                    f"(col + width = {col + width} > {max_cols})."
                )

        # Check tab assignment if dashboard declares tabs
        if declared_tabs:
            tab_name = elem.get('tab_name')
            if not tab_name:
                errors.append(
                    f"[{dash_name} -> {ename}] Missing 'tab_name'. Dashboard defines tabs "
                    f"({', '.join(sorted(declared_tabs))}) but element is not assigned to any tab."
                )
            elif tab_name not in declared_tabs:
                errors.append(
                    f"[{dash_name} -> {ename}] 'tab_name: {tab_name}' does not match any declared tab "
                    f"({', '.join(sorted(declared_tabs))})."
                )

        # Check modern2026: true requirement on supported elements
        if etype in MODERN2026_SUPPORTED:
            if not elem.get('modern2026'):
                errors.append(
                    f"[{dash_name} -> {ename}] Element type '{etype}' must have 'modern2026: true' "
                    "for modern rendering engine compliance."
                )

        # Check modern2026 must be omitted on unsupported elements
        if etype in MODERN2026_UNSUPPORTED or etype == 'text':
            if elem.get('modern2026'):
                errors.append(
                    f"[{dash_name} -> {ename}] Element type '{etype}' does NOT support 'modern2026'. "
                    "Omit 'modern2026: true' to avoid rendering errors."
                )

        # Check looker_grid / table font sizes & row_groups invariants
        if etype in ('looker_grid', 'table'):
            if elem.get('modern2026'):
                for font_key in ('rows_font_size', 'header_font_size'):
                    if font_key in elem and isinstance(elem[font_key], str):
                        errors.append(
                            f"[{dash_name} -> {ename}] '{font_key}: {elem[font_key]}' is a string on a modern2026 {etype}. "
                            "String font sizes cause NaN (0px) row heights and render blank tables. Use a numeric pixel integer (e.g. 12)."
                        )
            row_groups = elem.get('row_groups')
            if isinstance(row_groups, dict) and row_groups.get('enabled') is True:
                if elem.get('table_enable_pagination') is True:
                    errors.append(
                        f"[{dash_name} -> {ename}] 'row_groups.enabled: true' is mutually exclusive with 'table_enable_pagination: true'."
                    )
                sparklines = elem.get('table_sparklines')
                if isinstance(sparklines, dict) and sparklines.get('enabled') is True:
                    errors.append(
                        f"[{dash_name} -> {ename}] 'row_groups.enabled: true' is mutually exclusive with 'table_sparklines.enabled: true'."
                    )
                group_fields = row_groups.get('row_grouping_fields')
                fields_list = elem.get('fields')
                if (
                    isinstance(group_fields, list)
                    and len(group_fields) > 0
                    and isinstance(fields_list, list)
                    and len(fields_list) > 0
                    and set(str(x) for x in fields_list).issubset(set(str(g) for g in group_fields))
                ):
                    errors.append(
                        f"[{dash_name} -> {ename}] 'row_grouping_fields' consumes all query fields ({fields_list}), "
                        "leaving no ungrouped leaf or measure columns."
                    )

        # Check single_value comparison configuration (primary_row, comparison_row & comparison_series)
        if etype == 'single_value' and elem.get('show_comparison'):
            primary_row = elem.get('primary_row', 'first')
            comp_row = elem.get('comparison_row')
            primary_series = elem.get('primary_series')
            comp_series = elem.get('comparison_series')
            fields_list = elem.get('fields') if isinstance(elem.get('fields'), list) else []
            has_dynamic = bool(elem.get('dynamic_fields'))

            if primary_row is not None and (not isinstance(primary_row, str) or primary_row not in VALID_COMPARISON_ROWS):
                errors.append(
                    f"[{dash_name} -> {ename}] Invalid 'primary_row: {primary_row}'. "
                    f"Must be one of {sorted(VALID_COMPARISON_ROWS)}."
                )

            if comp_row is not None:
                if not isinstance(comp_row, str) or comp_row not in VALID_COMPARISON_ROWS:
                    errors.append(
                        f"[{dash_name} -> {ename}] Invalid 'comparison_row: {comp_row}'. "
                        f"Must be one of {sorted(VALID_COMPARISON_ROWS)} ('first', 'second', 'last', 'total')."
                    )
                elif (
                    comp_row == primary_row
                    and not has_dynamic
                    and not elem.get('pivots')
                    and ((primary_series and comp_series and primary_series == comp_series) or len(fields_list) == 1)
                ):
                    errors.append(
                        f"[{dash_name} -> {ename}] 'comparison_row: {comp_row}' matches 'primary_row: {primary_row}' on the same series, "
                        "which compares a cell against itself (0% change). Use 'second' (prior row), 'last' (oldest/baseline row), 'total' (totals row), or compare two distinct measures."
                    )

            if comp_series and fields_list and not has_dynamic and not elem.get('pivots') and str(comp_series) not in [str(f) for f in fields_list]:
                errors.append(
                    f"[{dash_name} -> {ename}] 'comparison_series: {comp_series}' is not present in element 'fields: {fields_list}'."
                )

        # Check series_types against Looker's 5 Highcharts-permitted series names
        series_types = elem.get('series_types')
        if isinstance(series_types, dict):
            for s_key, s_val in series_types.items():
                if str(s_val) not in VALID_SERIES_TYPES:
                    errors.append(
                        f"[{dash_name} -> {ename}] Invalid series_types['{s_key}']: '{s_val}'. "
                        f"Looker's Highcharts adapter permits only {sorted(VALID_SERIES_TYPES)} "
                        "(never 'looker_*', 'spline', or 'areaspline')."
                    )

        # Check Excel value_format / comparison_value_format section & condition limits
        for fmt_key in ('value_format', 'comparison_value_format'):
            fmt_val = elem.get(fmt_key)
            if isinstance(fmt_val, str) and fmt_val.strip():
                cond_count = _count_condition_brackets(fmt_val)
                sec_count = len(_split_unquoted_semicolons(fmt_val))
                if cond_count > 2 or sec_count > 3:
                    errors.append(
                        f"[{dash_name} -> {ename}] '{fmt_key}' has {sec_count} sections and {cond_count} conditional brackets. "
                        "Looker's Excel format parser allows at most 3 sections (up to 2 [condition] branches + 1 fallback) "
                        "and rejects 4+ conditional sections with 'Invalid value_format'."
                    )

        # Check looker_boxplot constraints: 0 pivots and omit series_labels (URL-encodes onto Y-axis title)
        if etype == 'looker_boxplot':
            if elem.get('pivots'):
                errors.append(
                    f"[{dash_name} -> {ename}] 'looker_boxplot' does not support 'pivots'. Remove 'pivots' and supply 2, 3, or 5 measures."
                )
            if elem.get('series_labels'):
                errors.append(
                    f"[{dash_name} -> {ename}] Omit 'series_labels' on 'looker_boxplot': Looker URL-encodes series_labels onto the Y-axis title (%20/%28/%29). "
                    "Set the Y-axis label via 'y_axes: [{label: ..., series: [{id: <first_measure>}]}]' instead."
                )

        # Check limit_displayed_rows_values schema & fill_fields trailing-cliff trap
        ldr_vals = elem.get('limit_displayed_rows_values')
        if isinstance(ldr_vals, dict):
            if 'position' in ldr_vals:
                errors.append(
                    f"[{dash_name} -> {ename}] 'limit_displayed_rows_values.position' is invalid LookML. "
                    "Use 'show_hide: show|hide' and 'first_last: first|last' alongside 'num_rows'."
                )
            if (
                elem.get('limit_displayed_rows') is True
                and ldr_vals.get('show_hide') == 'hide'
                and ldr_vals.get('first_last') == 'last'
                and elem.get('fill_fields')
            ):
                errors.append(
                    f"[{dash_name} -> {ename}] 'fill_fields' combined with 'limit_displayed_rows_values: {{show_hide: hide, first_last: last}}' "
                    "fills an empty future period row so hiding the last row drops the filled blank period instead of the partial current period. Remove 'fill_fields'."
                )

        # Check y_axes series structure: series MUST be objects with 'id', not plain strings
        if 'y_axes' in elem and isinstance(elem['y_axes'], list):
            for axis_idx, y_axis in enumerate(elem['y_axes']):
                if isinstance(y_axis, dict) and 'series' in y_axis:
                    series_list = y_axis['series']
                    if isinstance(series_list, list):
                        for s_idx, s_entry in enumerate(series_list):
                            if isinstance(s_entry, str):
                                errors.append(
                                    f"[{dash_name} -> {ename}] y_axes[{axis_idx}].series[{s_idx}] is a plain string ('{s_entry}'). "
                                    "It must be an object with an 'id' key (e.g. `{{id: '{s_entry}'}}`). "
                                    "Passing strings causes fatal frontend crash: \"Cannot create property 'id' on string\"."
                                )

        # Check listen filter references against declared filters and vis_filter single-element binding
        listen = elem.get('listen')
        if isinstance(listen, dict):
            for filter_ref in listen.keys():
                fref_str = str(filter_ref)
                if fref_str in vis_filters:
                    vis_filter_bind_counts[fref_str] = vis_filter_bind_counts.get(fref_str, 0) + 1
                if declared_filters and fref_str not in declared_filters:
                    errors.append(
                        f"[{dash_name} -> {ename}] 'listen' references undeclared filter '{filter_ref}' "
                        f"(declared filters: {sorted(declared_filters)})."
                    )

    for vf_name, bind_count in sorted(vis_filter_bind_counts.items()):
        if bind_count > 1:
            errors.append(
                f"[{dash_name}] Tile-scoped filter '{vf_name}' ('vis_filter: true') is bound to {bind_count} elements. "
                "A vis_filter can only bind to a single visualization element."
            )

    # 3b. Validate Dashboard Tile Group bounds & tab consistency
    for gname, g_elem in group_defs.items():
        g_tab = g_elem.get('tab_name')
        g_width = g_elem.get('width')
        g_height = g_elem.get('height')
        max_child_bottom = 0
        for cname, c_elem in group_children.get(gname, []):
            if declared_tabs and c_elem.get('tab_name') != g_tab:
                errors.append(
                    f"[{dash_name} -> {cname}] Belongs to group '{gname}' (tab '{g_tab}') but has tab_name '{c_elem.get('tab_name')}'. "
                    "Group containers and their children must reside on the same tab."
                )
            c_col = c_elem.get('col')
            c_width = c_elem.get('width')
            if isinstance(g_width, int) and isinstance(c_col, int) and isinstance(c_width, int):
                if c_col + c_width > g_width:
                    errors.append(
                        f"[{dash_name} -> {cname}] Relative horizontal bounds inside group '{gname}' exceed parent width "
                        f"(col={c_col} + width={c_width} = {c_col + c_width} > parent width={g_width})."
                    )
            c_row = c_elem.get('row')
            c_height = c_elem.get('height')
            if isinstance(c_row, int) and isinstance(c_height, int):
                max_child_bottom = max(max_child_bottom, c_row + c_height)
        if isinstance(g_height, int) and max_child_bottom > 0:
            min_required_height = group_header_rows + max_child_bottom
            if g_height < min_required_height:
                errors.append(
                    f"[{dash_name} -> {gname}] Group container height={g_height} is too small to enclose children "
                    f"(requires >= {min_required_height} = {group_header_rows} header row(s) + max child bottom {max_child_bottom})."
                )

    # 4. Check crossfilter_enabled across multiple explores
    if dash.get('crossfilter_enabled') is True and len(distinct_explores) > 1:
        explore_list = ", ".join(f"{m}.{e}" for m, e in sorted(distinct_explores))
        errors.append(
            f"[{dash_name}] 'crossfilter_enabled: true' is set on a dashboard querying multiple explores ({explore_list}). "
            "This triggers Looker's 'Unable to cross-filter. Tiles from multiple explores have been added to this dashboard' warning banner. "
            "Set 'crossfilter_enabled: false'."
        )

    return errors


def validate_file(filepath):
    all_errors = []
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            raw_text = f.read()
            for match in LEGACY_YES_NO_RE.finditer(raw_text):
                key_name, bad_bool = match.group(1), match.group(2)
                replacement = "true" if bad_bool.lower() == "yes" else "false"
                all_errors.append(
                    f"Legacy LookML boolean '{key_name}: {bad_bool}' detected in {filepath}. "
                    f"Use YAML boolean '{key_name}: {replacement}' instead."
                )
            content = yaml.safe_load(raw_text)
    except Exception as e:
        return [f"YAML parse error in {filepath}: {e}"]

    if not content:
        return [f"File {filepath} is empty."]

    dashboards = content if isinstance(content, list) else [content]
    for dash in dashboards:
        if isinstance(dash, dict):
            all_errors.extend(validate_dashboard_dict(dash, filepath))
    return all_errors


def main():
    parser = argparse.ArgumentParser(description="Validate LookML Dashboard for fatal rendering issues.")
    parser.add_argument("paths", nargs="+", help="LookML dashboard file(s) or directories to validate.")
    args = parser.parse_args()

    files_to_check = []
    for p in args.paths:
        if os.path.isfile(p):
            files_to_check.append(p)
        elif os.path.isdir(p):
            for root, _, files in os.walk(p):
                for f in files:
                    if f.endswith('.dashboard.lookml') or f.endswith('.dashboard.lkml') or f.endswith('.lookml'):
                        files_to_check.append(os.path.join(root, f))

    if not files_to_check:
        print("No dashboard LookML files found to validate.")
        sys.exit(0)

    total_errors = 0
    for fpath in files_to_check:
        errors = validate_file(fpath)
        if errors:
            total_errors += len(errors)
            print(f"\n❌ FAIL: {fpath} ({len(errors)} error{'s' if len(errors) > 1 else ''})")
            for err in errors:
                print(f"   • {err}")
        else:
            print(f"✅ PASS: {fpath}")

    if total_errors > 0:
        print(f"\nValidation failed with {total_errors} total rendering error(s).")
        sys.exit(1)
    else:
        print(f"\nAll {len(files_to_check)} dashboard file(s) passed validation.")
        sys.exit(0)


if __name__ == '__main__':
    main()
