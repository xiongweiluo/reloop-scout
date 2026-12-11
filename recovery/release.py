"""Minimum acceptance conditions for applicable catalogue inspection profiles."""

PROFILES = {
    "panel_unit": {
        "identity_fittings": "Check the label and installed fittings against the count. Document missing or damaged fittings for replacement.",
        "panel_integrity": "Check panel faces, edges, core and joints for damage or swelling. Inspect beneath any visible marks.",
        "assembly_stability": "The assembled unit stands stable and its joints remain secure during inspection.",
    },
    "seat": {
        "seat_connections": "Both seat-to-frame connections are undamaged, aligned and correctly seated.",
        "bolt_engagement": "Both connection bolts engage the intended holes as specified for the article.",
        "specified_washers": "The washers at both connections match the article's verified fitting specification and are correctly installed.",
        "seat_function": "After hardware verification, a qualified functional check confirms stability and no recurrence of the reported seat movement.",
    },
    "shelf": {
        "shelf_seating": "Each shelf is correctly seated and secure on all its supports.",
        "foot_contact": "All feet contact a level floor and the unit stands stable.",
        "frame_shape": "Inspection of the full frame finds no distortion, bending or other damage affecting use.",
        "edge_condition": "All exposed frame and shelf edges are free of sharp projections, burrs or other hazardous damage.",
    },
}

# Older records retain the wording that staff originally signed off.
PREVIOUS_PANEL_WORDING = {
    "identity_fittings": "The label matches the article or variant and all specified fittings are present and correctly installed.",
    "panel_integrity": "Inspection below and around the damaged finish finds intact panel material, core and joints with no deeper damage.",
}

LEGACY_RULES = tuple(key for group in PROFILES.values() for key in group)

SCOPE_CHECK = {"component_scope": "Identify the physical component and record which fittings accompany it. Exclude unconfirmed accessories from the order."}
FRONT_CHECKS = {
    **SCOPE_CHECK,
    "edge_and_core": "The inspected edge has no hazardous projection and the substrate remains sound. Document any cosmetic defect and its extent.",
    "mounting_face": "Check attachment points for damage and confirm suitability for the intended use.",
}
PROFILES.update({
    "detached_front": FRONT_CHECKS,
    "covered_front": {**FRONT_CHECKS, "obscured_finish": "An unobstructed view or hands-on inspection establishes the underlying finish condition and confirms that remaining damage is cosmetic."},
    "glass_door": {**SCOPE_CHECK, "frame_integrity": "A qualified inspection documents the extent of any split and confirms that the frame and hinge area are sound for the intended use.",
                   "glass_retention": "Verify that the glazing and its retainers are secure and record the physical findings."},
    "drawer_body": {"body_condition": "The inspected drawer body, joints and mounting interfaces are sound for the intended use.",
                    "drawer_function": "A qualified physical function check confirms the intended configuration operates correctly.",
                    "runner_scope": "Record which runners are physically present and their fit, or document why runners are excluded from this body-only disposition."},
})
FITTING_REQUIREMENTS = {"identity_fittings", "component_scope", "specified_washers", "runner_scope", "disposition_review"}
OPTIONAL_REQUIREMENTS = {"runner_scope"}
GENERIC_CHECK = {"disposition_review": "Record a physical condition and fitting-scope inspection for the intended disposition, including any unknown fittings."}


def minimum_requirements(product):
    profile = product.get("release_profile")
    if profile:
        if profile not in PROFILES:
            raise ValueError("The article has an unknown release profile. Review the catalogue.")
        return PROFILES[profile]
    return GENERIC_CHECK


RULES = {key: value for group in PROFILES.values() for key, value in group.items()}
