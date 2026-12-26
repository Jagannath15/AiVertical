"""late-prs.groovy only runs inside Jenkins; these check what ties it to the
rest of the repo."""


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


SCRIPT = read("jenkins/init.groovy.d/late-prs.groovy")
PIPELINE = read("Jenkinsfile")


def test_image_replaces_the_script_in_an_existing_jenkins_home():
    assert "/usr/share/jenkins/ref/init.groovy.d/late-prs.groovy.override" in read("jenkins/Dockerfile")


def test_script_and_pipeline_agree_on_what_a_skipped_branch_looks_like():
    # No open PR -> NOT_BUILT, which is the result the script looks for.
    skipped = PIPELINE[PIPELINE.index("if (!pr || pr == 'none')"):PIPELINE.index("env.PR_NUMBER = pr")]
    assert "currentBuild.result = 'NOT_BUILT'" in skipped
    assert "last.getResult() == Result.NOT_BUILT" in SCRIPT


def test_branches_the_pipeline_never_reviews_are_left_alone():
    # Otherwise a PR from main would be rebuilt although it is always skipped.
    assert "if (branch in ['main', 'master'])" in PIPELINE
    assert 'neverReviewed = ["main", "master"]' in SCRIPT
