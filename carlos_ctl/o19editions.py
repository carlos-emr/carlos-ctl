# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Clinical projection of original OSCAR Pro Rourke 2020 records.

The generic archive retains the complete source, including archived visits.
The clinical destination already has a native 2020 table. Its additional
fields must remain NULL, just as on an older visit without those questions.
"""

from . import o19forms as forms

F17, FLAGS = forms.ROURKE
F20 = "formRourke2020"
ACTIVE = "s.`archived` = 0"


def compatible(left, right):
    """Allow the known Pro Latin-1 to Unicode and varchar to text widenings."""
    if left["type"] not in ("char", "varchar", "text"):
        return forms._compatible(left, right)
    if (left.get("charset") not in ("latin1", "utf8mb3", "utf8", "utf8mb4")
            or right.get("charset") != "utf8mb4" or right.get("generated")
            or left["nullable"] != right["nullable"]):
        return False
    if left["type"] == right["type"]:
        return left["char_len"] <= right["char_len"]
    return left["type"] == "varchar" and right["type"] == "text" and left["char_len"] <= right["char_len"]


def precheck(query, src, src_info, dst_info, entries):
    """Accept the reviewed 162-column profile and its exact answer discriminator."""
    problems = []
    if F20 not in src_info:
        if any(t.lower() == F20.lower() for t in src_info):
            return [F20 + ": normalize the spelling of the source table"]
        return []
    relation = forms._table(src, F20)
    columns = src_info[F20]
    target = dst_info.get(F20, {})
    profile = set(entries.get(F17, {}).get("cols", [])) | {"archived"}
    if (len(profile) != 162 or set(columns) != profile or not profile <= set(target)
            or FLAGS not in src_info or entries.get(FLAGS, {}).get("native_form") != forms.RULE
            or entries.get(F17, {}).get("native_form") != forms.RULE
            or F20 in entries):
        return [F20 + ": expected the original 162 columns and a shared native answer table"]
    if any(not compatible(columns[k], target[k]) for k in columns):
        return [F20 + ": incompatible column types, text capacity or nullability"]
    if any(not target[k]["nullable"] or target[k].get("default") is not None or target[k].get("generated")
           for k in set(target) - profile):
        return [F20 + ": an absent field would receive a value"]
    if int(query(f"SELECT EXISTS(SELECT 1 FROM {relation} GROUP BY ID HAVING COUNT(*) > 1)")[0][0]):
        problems.append(F20 + ": duplicate visit numbers")
    patients = forms._table(src, "demographic")
    if ("demographic_no" not in src_info.get("demographic", {}) or int(query(
            f"SELECT EXISTS(SELECT 1 FROM {relation} s LEFT JOIN {patients} d "
            "ON d.demographic_no=s.demographic_no WHERE s.ID IS NULL OR s.ID<=0 "
            "OR d.demographic_no IS NULL OR s.demographic_no<=0 "
            "OR s.archived IS NULL OR s.archived NOT IN (0,1))")[0][0])):
        problems.append(F20 + ": missing patient, invalid ID or unknown archive status")
    return problems


def _same_visits(query, src, dst, src_info, dst_info):
    """An exact replay may resume. Any missing, extra or altered row needs review."""
    if F20 not in src_info:
        return []
    original, live = forms._table(src, F20), forms._table(dst, F20)
    same = " AND ".join(forms._equal(k, v) for k, v in src_info[F20].items())
    absent = "".join(" AND d." + forms._ident(k) + " IS NULL"
                     for k in sorted(set(dst_info[F20]) - set(src_info[F20])))
    sql = (f"SELECT (SELECT COUNT(*) FROM {original} s WHERE {ACTIVE}) = (SELECT COUNT(*) FROM {live}) "
           f"AND NOT EXISTS(SELECT 1 FROM {original} s LEFT JOIN {live} d ON d.ID=s.ID "
           f"WHERE {ACTIVE} AND (d.ID IS NULL OR NOT ({same}{absent})))")
    if not int(query(sql)[0][0]):
        return [F20 + ": missing, changed or unexpected visits, or fabricated values"]
    patients = forms._table(dst, "demographic")
    if int(query(f"SELECT EXISTS(SELECT 1 FROM {live} d LEFT JOIN {patients} p "
                 "ON p.demographic_no=d.demographic_no WHERE p.demographic_no IS NULL)")[0][0]):
        return [F20 + ": missing live patient"]
    return []


def verify(query, src, dst, src_info, dst_info):
    if F20 not in src_info:
        return []
    from . import o19chart
    problems = _same_visits(query, src, dst, src_info, dst_info)
    original = forms._table(src, F20)
    highest = int(query(f"SELECT IFNULL(MAX(ID),0) FROM {original}")[0][0])
    if o19chart._next_id(query, dst, F20) <= highest:
        problems.append(F20 + ": next ID could reuse an archived visit number")
    return problems


def copy(query, src, dst, src_info, dst_info):
    """Write active visits once. The caller already captured the entire source table."""
    if F20 not in src_info:
        return
    original, live = forms._table(src, F20), forms._table(dst, F20)
    if not int(query(f"SELECT EXISTS(SELECT 1 FROM {live})")[0][0]):
        names = ", ".join(forms._ident(k) for k in src_info[F20])
        query(f"INSERT INTO {live} ({names}) SELECT {names} FROM {original} s WHERE {ACTIVE}")
    errors = _same_visits(query, src, dst, src_info, dst_info)
    if errors:
        raise RuntimeError("; ".join(errors))
    # Never issue an ID that belonged to an archived visit.
    highest = int(query(f"SELECT IFNULL(MAX(ID),0) FROM {original}")[0][0])
    from . import o19chart
    if highest and o19chart._next_id(query, dst, F20) <= highest:
        query(f"ALTER TABLE {live} AUTO_INCREMENT = {highest + 1}")
