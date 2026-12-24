package com.igdigitallab.cardloop;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public class ExternalLinksTest {

    @Test
    public void onlyTheOperatorsCockpitMayOpenTheApp() {
        assertTrue(ExternalLinks.isCockpitLink("https", "cockpit.example", "cockpit.example"));
        assertTrue(ExternalLinks.isCockpitLink("HTTPS", "Cockpit.Example", "cockpit.example"));
        assertFalse(ExternalLinks.isCockpitLink("http", "cockpit.example", "cockpit.example"));
        assertFalse(ExternalLinks.isCockpitLink("https", "evil.example", "cockpit.example"));
        assertFalse(ExternalLinks.isCockpitLink("https", "cockpit.example.evil.example", "cockpit.example"));
        assertFalse(ExternalLinks.isCockpitLink("https", null, "cockpit.example"));
    }

    @Test
    public void theBundledShellIsNotTheCockpit() {
        assertTrue(ExternalLinks.isShellUrl("https://localhost/"));
        assertTrue(ExternalLinks.isShellUrl("https://localhost/?cops-setup=1"));
        assertTrue(ExternalLinks.isShellUrl(null));
        assertFalse(ExternalLinks.isShellUrl("https://cockpit.example/"));
        assertFalse(ExternalLinks.isShellUrl("https://localhost.example/"));
    }
}
