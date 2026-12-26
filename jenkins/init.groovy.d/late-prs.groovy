// Reviews pull requests that are opened after their branch was built.
//
// Jenkins builds each commit once, about a minute after the push. With no PR
// open by then, the pipeline ends as NOT_BUILT, and opening the PR later
// changes no commit, so nothing would build it again. This runs every minute
// in every multibranch job, and rebuilds such a branch once its PR exists.
//
// GitHub is asked only when a branch is waiting for a PR: one request per
// repository, with the credential that repository's job checks out with.
import com.cloudbees.plugins.credentials.CredentialsProvider
import com.cloudbees.plugins.credentials.common.StandardUsernamePasswordCredentials
import groovy.json.JsonSlurper
import hudson.model.CauseAction
import hudson.model.Result
import hudson.security.ACL
import hudson.triggers.TimerTrigger
import java.time.Instant
import java.util.concurrent.TimeUnit
import java.util.logging.Level
import java.util.logging.Logger
import jenkins.model.Jenkins
import jenkins.plugins.git.AbstractGitSCMSource
import jenkins.plugins.git.GitSCMSource
import jenkins.scm.api.SCMHead
import jenkins.scm.api.SCMRevisionAction
import jenkins.util.Timer
import org.jenkinsci.plugins.workflow.multibranch.WorkflowMultiBranchProject

def log = Logger.getLogger("aivertical.late-prs")

// The pipeline never reviews these (Jenkinsfile, "Detect PR").
def neverReviewed = ["main", "master"]
// A build that began up to this long after the PR was opened may still have
// missed it. Later than that it is not repeated, so nothing can loop.
def graceMillis = 60_000L

def openPullRequests = { String repo, String token ->
    def conn = new URL("https://api.github.com/repos/${repo}/pulls?state=open&sort=created&direction=desc&per_page=100").openConnection()
    conn.connectTimeout = 15_000
    conn.readTimeout = 15_000
    conn.setRequestProperty("Accept", "application/vnd.github+json")
    conn.setRequestProperty("User-Agent", "AiVertical/1.0")
    conn.setRequestProperty("Authorization", "Bearer " + token)
    conn.inputStream.withCloseable { new JsonSlurper().parse(it, "UTF-8") }
}

def checkProject = { WorkflowMultiBranchProject project ->
    if (project.isDisabled()) return
    def source = project.getSCMSources().find { it instanceof GitSCMSource }
    def match = source?.remote =~ /^https:\/\/github\.com\/([\w.-]+\/[\w.-]+?)(?:\.git)?$/
    if (!source || !match) return
    String repo = match[0][1]

    def waiting = [:]  // branch name -> its job
    project.getItems().each { job ->
        def head = SCMHead.HeadByItem.findHead(job)
        def last = job.getLastBuild()
        if (head && !(head.name in neverReviewed) && last && !last.isBuilding() && !job.isInQueue()
                && last.getResult() == Result.NOT_BUILT) {
            waiting[head.name] = job
        }
    }
    if (!waiting) return

    def credentials = CredentialsProvider.lookupCredentialsInItem(
        StandardUsernamePasswordCredentials, project, ACL.SYSTEM2, []).find { it.id == source.credentialsId }
    if (!credentials) {
        log.warning("${project.fullName}: credential '${source.credentialsId}' not found")
        return
    }
    openPullRequests(repo, credentials.password.plainText).each { pr ->
        def job = waiting[pr.head.ref]
        // A fork may use the same branch name; its commits are not built here.
        if (!job || !repo.equalsIgnoreCase(pr.head.repo?.full_name)) return
        def last = job.getLastBuild()
        def revision = last.getAction(SCMRevisionAction)?.revision
        // A newer commit gets its own build from the normal scan.
        if (!(revision instanceof AbstractGitSCMSource.SCMRevisionImpl) || revision.hash != pr.head.sha) return
        if (last.startTimeInMillis > Instant.parse(pr.created_at).toEpochMilli() + graceMillis) return
        log.info("${job.fullName}: PR #${pr.number} was opened after build #${last.number}, building again")
        job.scheduleBuild2(0, new CauseAction(new TimerTrigger.TimerTriggerCause()))
    }
}

def checkAll = {
    def context = ACL.as2(ACL.SYSTEM2)
    try {
        Jenkins.get().getAllItems(WorkflowMultiBranchProject).each { project ->
            try {
                checkProject(project)
            } catch (Exception e) {
                log.log(Level.WARNING, "${project.fullName}: checking for late pull requests failed", e)
            }
        }
    } finally {
        context.close()
    }
}

Timer.get().scheduleWithFixedDelay({
    // An escaping exception would cancel every later run.
    try { checkAll() } catch (Throwable t) { log.log(Level.WARNING, "late pull request check failed", t) }
} as Runnable, 1, 1, TimeUnit.MINUTES)
log.info("watching for pull requests opened after their branch was built")
