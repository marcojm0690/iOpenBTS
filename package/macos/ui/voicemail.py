"""Voicemail on the cell: FreeSWITCH's mod_voicemail, with the pieces of its configuration that
the generated freeswitch.xml needs. This module only writes XML; openbts_ui.py runs FreeSWITCH.

  * a call to a phone that does not answer in RING_SECONDS, is busy, is switched off or is
    not on the cell leaves a message in that phone's mailbox (the cell number);
  * dialling 700 from a phone plays that phone's own messages and no one else's: the mailbox
    is chosen by the cell from the caller's identity, never by what the caller dials;
  * nothing outside the cell can reach a mailbox: the trunk context has no voicemail rule.

The prompts are FreeSWITCH's English ones (Homebrew installs them under share/ and etc/).
"""

import os
from xml.sax.saxutils import quoteattr

RING_SECONDS = 25
MAX_MESSAGE_SECONDS = 60
MAILBOX_DOMAIN = "127.0.0.1"
CHECK_NUMBER = "700"

BREW = os.environ.get("OPENBTS_BREW", "/opt/homebrew")
SOUNDS = os.path.join(BREW, "opt", "freeswitch", "share", "freeswitch", "sounds", "en", "us", "callie")
LANGUAGE = os.path.join(BREW, "etc", "freeswitch", "lang", "en", "en.xml")

# Why a call to a phone did not connect: leave a message. A caller who hangs up first never gets here.
FAILURES = ("NO_ANSWER,USER_BUSY,NO_USER_RESPONSE,UNALLOCATED_NUMBER,USER_NOT_REGISTERED,"
            "DESTINATION_OUT_OF_ORDER,NORMAL_TEMPORARY_FAILURE,RECOVERY_ON_TIMER_EXPIRE,CALL_REJECTED,"
            "NORMAL_UNSPECIFIED,SUBSCRIBER_ABSENT,NO_ROUTE_DESTINATION,NETWORK_OUT_OF_ORDER,"
            "REQUESTED_CHAN_UNAVAIL,SERVICE_UNAVAILABLE")


def available():
    """Voicemail needs the prompts and the language file that come with FreeSWITCH."""
    return os.path.isfile(LANGUAGE) and os.path.isdir(SOUNDS)


MODULES = ("voicemail", "sndfile", "say_en")


def variables_xml():
    """Where the prompts are; the language file refers to it."""
    return '<X-PRE-PROCESS cmd="set" data=%s/>' % quoteattr("sound_prefix=" + SOUNDS)


def link_languages(conf_dir):
    """FreeSWITCH reads the English phrases (which refer to each other by relative paths) from
    conf/lang, as in its stock configuration: link that to Homebrew's."""
    link = os.path.join(conf_dir, "lang")
    if os.path.islink(link) and os.readlink(link) == os.path.dirname(os.path.dirname(LANGUAGE)):
        return
    if os.path.lexists(link):
        os.remove(link)
    os.symlink(os.path.dirname(os.path.dirname(LANGUAGE)), link)


def languages_xml():
    # the preprocessor replaces the whole line that holds the include, so the tags need lines of their own
    return ('<section name="languages">\n    <X-PRE-PROCESS cmd="include" data="lang/en/*.xml"/>\n'
            '  </section>')


def profile_xml():
    """mod_voicemail's profile: wav files, a minute at most, no e-mail, and the stock key map."""
    return """<configuration name="voicemail.conf"><settings/><profiles><profile name="default">
      <param name="file-extension" value="wav"/>
      <param name="terminator-key" value="#"/>
      <param name="max-login-attempts" value="3"/>
      <param name="digit-timeout" value="10000"/>
      <param name="min-record-len" value="2"/>
      <param name="max-record-len" value="%d"/>
      <param name="max-retries" value="3"/>
      <param name="tone-spec" value="%%(1000, 0, 640)"/>
      <param name="play-new-messages-key" value="1"/>
      <param name="play-saved-messages-key" value="2"/>
      <param name="login-keys" value="0"/>
      <param name="main-menu-key" value="0"/>
      <param name="config-menu-key" value="5"/>
      <param name="record-greeting-key" value="1"/>
      <param name="choose-greeting-key" value="2"/>
      <param name="change-pass-key" value="6"/>
      <param name="record-name-key" value="3"/>
      <param name="record-file-key" value="3"/>
      <param name="listen-file-key" value="1"/>
      <param name="save-file-key" value="2"/>
      <param name="delete-file-key" value="7"/>
      <param name="undelete-file-key" value="8"/>
      <param name="pause-key" value="0"/>
      <param name="restart-key" value="1"/>
      <param name="ff-key" value="6"/>
      <param name="rew-key" value="4"/>
      <param name="skip-greet-key" value="#"/>
      <param name="previous-message-key" value="1"/>
      <param name="next-message-key" value="3"/>
      <param name="skip-info-key" value="*"/>
      <param name="repeat-message-key" value="0"/>
      <param name="record-silence-threshold" value="200"/>
      <param name="record-silence-hits" value="2"/>
      <param name="allow-empty-password-auth" value="true"/>
    </profile></profiles></configuration>""" % MAX_MESSAGE_SECONDS


def directory_xml(numbers):
    """A mailbox for every phone on the cell. No password: nobody dials into a mailbox by name."""
    users = "".join('<user id=%s><params/></user>' % quoteattr(n) for n in sorted(set(numbers.values())))
    return ('<section name="directory"><domain name=%s><params/><users>%s</users></domain></section>'
            % (quoteattr(MAILBOX_DOMAIN), users))


def before_bridge():
    """Actions before the bridge to a phone: wait RING_SECONDS, and carry on to the mailbox only for the
    reasons in FAILURES. Any other end (the caller hanging up, the call answered and finished) ends the call."""
    return """          <action application="set" data="hangup_after_bridge=true"/>
          <action application="set" data="continue_on_fail=%s"/>
          <action application="set" data="call_timeout=%d"/>""" % (FAILURES, RING_SECONDS)


def after_failed_bridge(number):
    """Actions that follow a bridge to the phone `number` when it did not connect."""
    return """          <action application="answer"/>
          <action application="voicemail" data=%s/>""" % quoteattr("default %s %s" % (MAILBOX_DOMAIN, number))


def check_extensions(numbers):
    """700, from a phone: its own mailbox. The caller's identity decides which; the cell, not the
    caller, supplies the mailbox, and the user is marked as authorised so no password is asked."""
    xml = []
    for imsi, number in numbers.items():
        xml.append("""      <extension name="voicemail-%s">
        <condition field="${sip_from_user}" expression="^IMSI%s$"/>
        <condition field="destination_number" expression="^%s$">
          <action application="answer"/>
          <action application="set" data="voicemail_authorized=true"/>
          <action application="voicemail" data=%s/>
        </condition>
      </extension>""" % (imsi, imsi, CHECK_NUMBER,
                         quoteattr("check default %s %s" % (MAILBOX_DOMAIN, number))))
    return "\n".join(xml)
