permit (
    principal in Role::"coordinator",
    action in [Action::"view", Action::"reassign", Action::"release", Action::"confirm_return"],
    resource is Pickup
);

permit (
    principal in Role::"coordinator",
    action == Action::"export",
    resource is Board
);

permit (
    principal in Role::"coordinator",
    action == Action::"view_board",
    resource is Board
);

permit (
    principal in Role::"volunteer",
    action == Action::"view_board",
    resource is Board
);

permit (
    principal in Role::"coordinator",
    action in [Action::"manage_drive", Action::"manage_people"],
    resource is Board
);

permit (
    principal in Role::"volunteer",
    action == Action::"claim",
    resource is Request
);

permit (
    principal in Role::"coordinator",
    action == Action::"assign",
    resource is Request
);

permit (
    principal in Role::"coordinator",
    action in [Action::"view_rescue", Action::"approve_rescue"],
    resource is Request
);

permit (
    principal is User,
    action in [Action::"view", Action::"confirm_pickup", Action::"report_delivery", Action::"cancel"],
    resource is Pickup
) when {
    resource.assignee == principal
};
