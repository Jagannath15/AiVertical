// Phases 2+3 — scanners, AI review, PR comment, status check.
// Phase 4 — on a push to main/master, ask the chatbot to reindex this repo.
// Secret found => abort immediately, before the AI Review stage can ever run.
//
// One pipeline for every repo: the Jenkins image bakes this file and scripts/
// into /opt/aivertical, and jobs the admin page creates run that copy against
// the repo they check out (the repo needs no Jenkinsfile). The scanners always
// come from the image, never from the PR's checkout, so a PR can't edit the
// scripts that judge it.

// Runs body with GITHUB_TOKEN set: a short-lived GitHub App installation token
// in jobs the admin page created (credential github-app-<owner>), else
// the `github-token` PAT that repos configured in jenkins.yaml use.
def withGitHubToken(Closure body) {
    if (env.GH_APP_CREDENTIALS) {
        withCredentials([usernamePassword(credentialsId: env.GH_APP_CREDENTIALS,
                                          usernameVariable: 'GH_APP_USER', passwordVariable: 'GITHUB_TOKEN')]) {
            body()
        }
    } else {
        withCredentials([string(credentialsId: 'github-token', variable: 'GITHUB_TOKEN')]) {
            body()
        }
    }
}

pipeline {
    agent any

    environment {
        AIV = '/opt/aivertical'
        // `python3 -m scripts.x` imports the image's scripts, and safe-path
        // mode stops Python from preferring a scripts/ folder in the checkout.
        PYTHONPATH = '/opt/aivertical'
        PYTHONSAFEPATH = '1'
    }

    options {
        timeout(time: 30, unit: 'MINUTES')
        skipDefaultCheckout()
        buildDiscarder(logRotator(numToKeepStr: '20'))
    }

    stages {
        stage('Checkout') {
            steps {
                script {
                    def scmVars = checkout(scm)
                    env.GIT_COMMIT = scmVars.GIT_COMMIT
                    env.GIT_BRANCH = scmVars.GIT_BRANCH
                    def remote = sh(script: 'git remote get-url origin', returnStdout: true).trim()
                    env.GH_REPO = remote.replaceAll('.*github\\.com[:/]', '').replaceAll('\\.git$', '')
                    // Only jobs the admin page created (named <owner>_<repo>, see
                    // scripts/jenkins_sync.py) use the App: it may be installed on
                    // some of an owner's repos and not on this one.
                    if (env.JOB_NAME.split('/')[0] == env.GH_REPO.toLowerCase().replace('/', '_')) {
                        env.GH_APP_CREDENTIALS = 'github-app-' + env.GH_REPO.split('/')[0].toLowerCase()
                    }
                }
            }
        }

        stage('Detect PR') {
            steps {
                withGitHubToken {
                    script {
                        def branch = (env.GIT_BRANCH ?: env.BRANCH_NAME ?: 'HEAD').replaceFirst('^origin/', '')
                        if (branch in ['main', 'master']) {
                            currentBuild.result = 'NOT_BUILT'
                            env.IS_MAIN_PUSH = 'true'
                            echo "Push to ${branch} — no PR to check. Skipping scanner stages."
                            return
                        }
                        def pr
                        withEnv(["PR_BRANCH=${branch}"]) {
                            pr = sh(
                                script: 'python3 -m scripts.github_api get-pr "$GH_REPO" "$PR_BRANCH"',
                                returnStdout: true
                            ).trim()
                        }
                        if (!pr || pr == 'none') {
                            currentBuild.result = 'NOT_BUILT'
                            echo "No open PR for branch ${branch}. Skipping scanner stages. Opening one starts a new build within about a minute."
                            return
                        }
                        env.PR_NUMBER = pr
                        echo "Detected PR #${pr} for branch ${branch}"
                        sh "python3 -m scripts.github_api set-status '${env.GH_REPO}' '${env.GIT_COMMIT}' pending 'Scanning...' jenkins/pr-check"
                    }
                }
            }
        }

        stage('Extract Merge Base') {
            when { expression { env.PR_NUMBER != null } }
            steps {
                sh 'git fetch --no-tags origin main || git fetch --no-tags origin master || true'
                script {
                    env.MERGE_BASE = sh(
                        script: 'git merge-base origin/main HEAD 2>/dev/null || git merge-base origin/master HEAD 2>/dev/null || git rev-parse HEAD^ 2>/dev/null || git rev-parse HEAD',
                        returnStdout: true
                    ).trim()
                }
                sh 'mkdir -p findings'
            }
        }

        stage('Scan Secrets') {
            when { expression { env.PR_NUMBER != null } }
            steps {
                script {
                    def rc = sh(script: 'bash "$AIV/scripts/scan_secrets.sh"', returnStatus: true)
                    if (rc != 0) {
                        withGitHubToken {
                            sh 'python3 -m scripts.post_comment'
                        }
                        error('Secret scan blocked the pipeline (secret found, or scan could not be verified) — aborted before any LLM call')
                    }
                }
            }
        }

        stage('Scan Code') {
            when { expression { env.PR_NUMBER != null } }
            steps { sh 'bash "$AIV/scripts/scan_code.sh"' }
        }

        stage('Scan Deps') {
            when { expression { env.PR_NUMBER != null } }
            steps { sh 'bash "$AIV/scripts/scan_deps.sh"' }
        }

        stage('Run Linters') {
            when { expression { env.PR_NUMBER != null } }
            steps { sh 'bash "$AIV/scripts/run_linters.sh"' }
        }

        stage('Run Tests') {
            when { expression { env.PR_NUMBER != null } }
            steps {
                script {
                    if (!fileExists('tests')) {
                        echo 'No tests/ folder in this repo, skipping tests.'
                        return
                    }
                    // The repo's own tests import the repo's code, not the image's.
                    def rc
                    withEnv(['PYTHONPATH=', 'PYTHONSAFEPATH=']) {
                        rc = sh(script: 'python3 -m pytest tests/ -v --tb=short > findings/test_output.txt 2>&1', returnStatus: true)
                    }
                    sh "python3 -m scripts.write_findings_json findings/tests.json pytest ${rc == 0 ? '1' : '0'} findings/test_output.txt"
                }
            }
        }

        stage('AI Review') {
            when { expression { env.PR_NUMBER != null } }
            steps {
                script {
                    try {
                        withCredentials([string(credentialsId: 'llm-api-key', variable: 'LLM_API_KEY')]) {
                            sh 'python3 -m scripts.ai_review'
                        }
                    } catch (org.jenkinsci.plugins.workflow.steps.FlowInterruptedException fie) {
                        // A build abort or the pipeline's own 30-minute timeout firing
                        // during this stage - never swallow that as "AI review skipped".
                        throw fie
                    } catch (Exception e) {
                        // Covers both an undefined llm-api-key credential (Jenkins throws
                        // before any Python runs) and a genuine ai_review.py crash - either
                        // way, degrade to skipped rather than fail the whole pipeline. The
                        // real exception class/message goes to the console log, not into a
                        // guessed "credential not configured" reason.
                        echo "AI Review stage did not complete, treating as skipped: ${e.toString()}"
                        sh '''python3 -c "import json; json.dump({'skipped': True, 'reason': 'AI Review stage error - see Jenkins console log'}, open('findings/ai_review.json', 'w'))"'''
                    }
                }
            }
        }

        stage('Trigger Chatbot Reindex') {
            when { expression { env.IS_MAIN_PUSH == 'true' } }
            steps {
                script {
                    try {
                        withCredentials([string(credentialsId: 'chatbot-reindex-secret', variable: 'REINDEX_SECRET')]) {
                            // Secret goes to curl on stdin (-H @-), never in argv where
                            // `ps` could see it. printf is a shell builtin, so it never
                            // appears in a process listing either. Single-quoted Groovy
                            // string: the shell, not Groovy, expands the variables.
                            sh '''
                                printf 'X-Reindex-Secret: %s\\n' "$REINDEX_SECRET" | \\
                                  curl -fsS --max-time 10 -X POST -H @- \\
                                  "${CHATBOT_INTERNAL_URL:-http://chatbot:8001}/internal/reindex/${GH_REPO}"
                            '''
                        }
                    } catch (org.jenkinsci.plugins.workflow.steps.FlowInterruptedException fie) {
                        throw fie
                    } catch (Exception e) {
                        // Fire-and-forget (design doc): a reindex problem must never
                        // fail the merge-to-main build. Covers an undefined
                        // chatbot-reindex-secret credential and a chatbot that is down.
                        echo "Chatbot reindex trigger failed, ignoring: ${e.toString()}"
                    }
                }
            }
        }

        stage('Post Results') {
            when { expression { env.PR_NUMBER != null } }
            steps {
                withGitHubToken {
                    sh 'python3 -m scripts.post_comment'
                }
            }
        }
    }

    post {
        always {
            echo "Pipeline finished. Result: ${currentBuild.currentResult}"
        }
        unsuccessful {
            script {
                if (env.PR_NUMBER != null && env.GIT_COMMIT) {
                    withGitHubToken {
                        sh "python3 -m scripts.github_api set-status '${env.GH_REPO}' '${env.GIT_COMMIT}' error 'Pipeline failed unexpectedly' jenkins/pr-check || true"
                    }
                }
            }
        }
        cleanup {
            deleteDir()
        }
    }
}
