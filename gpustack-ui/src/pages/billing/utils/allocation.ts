type ProjectOwner = { owner_principal_id?: number | null };

export function allocationOwnerFields(
  projectId: number | string,
  projectCache: Partial<Record<number, ProjectOwner>>,
  original?: ProjectOwner & { project_id?: number | string }
): ProjectOwner {
  const id = Number(projectId);
  const cached = projectCache[id];
  const owner = cached
    ? cached.owner_principal_id
    : original && id === Number(original.project_id)
      ? original.owner_principal_id
      : undefined;

  return owner === undefined ? {} : { owner_principal_id: owner };
}
