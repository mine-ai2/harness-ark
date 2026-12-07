#!/usr/bin/env bash
# Shared by deploy/scripts/provision.sh and deploy/scripts/add-deploy-env.sh.
# Sourced, never executed.
#
# A production harness environment holds a deploy SSH key and model keys, and
# every talos-deploy run offers it a job. What keeps those secrets from an
# unreviewed branch is the environment's own protection, so nothing here sets
# a value, or lists an environment for deploys, unless that protection is in
# place: the environment exists, admits only the branch `main`, and has a
# required reviewer.

# gh_env_problem <owner/repo> <environment>
# Prints nothing and returns 0 when the environment is protected as above.
# Otherwise prints one line saying what is wrong and returns 1.
gh_env_problem() {
    local repo="$1" env="$2" row custom reviewers policies
    row="$(gh api "repos/$repo/environments/$env" --jq '[(.deployment_branch_policy.custom_branch_policies // false | tostring), ([.protection_rules[]? | select(.type == "required_reviewers") | .reviewers[]?] | length | tostring)] | @tsv' 2>/dev/null)" || {
        echo "GitHub environment $env does not exist in $repo (or this gh login cannot read it)"
        return 1
    }
    custom="${row%%$'\t'*}"
    reviewers="${row#*$'\t'}"
    if [[ $custom != true ]]; then
        echo "GitHub environment $env in $repo does not limit which branches may deploy to it"
        return 1
    fi
    policies="$(gh api "repos/$repo/environments/$env/deployment-branch-policies" --paginate --jq '.branch_policies[] | [(.type // "branch"), .name] | @tsv' 2>/dev/null)" || {
        echo "could not read the deployment branches of GitHub environment $env in $repo"
        return 1
    }
    if [[ $policies != $'branch\tmain' ]]; then
        echo "GitHub environment $env in $repo must admit the branch main and nothing else"
        return 1
    fi
    if [[ ! $reviewers =~ ^[1-9][0-9]*$ ]]; then
        echo "GitHub environment $env in $repo has no required reviewer"
        return 1
    fi
    return 0
}
