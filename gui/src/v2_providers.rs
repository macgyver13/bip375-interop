//! The Providers screen: the registry from `sp_interop.cli providers --json`, the
//! onboarding ladder, and one row per provider with its role chips.

use crate::v2::copy_menu;
use eframe::egui::{self, RichText};
use serde::Deserialize;
use std::collections::BTreeMap;

pub const ROLES: [&str; 9] = [
    "create", "contribute", "resolve", "sign", "finalize", "extract", "judge", "receive", "spend",
];
/// The provider that Level 0 (conformance) needs.
const REFERENCE: &str = "bip375-reference";

#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Provider {
    #[serde(skip)]
    pub id: String,
    pub name: String,
    pub kind: String,
    pub kit: bool,
    pub installed: bool,
    pub reason: Option<String>,
    pub roles: Vec<String>,
    pub source: Source,
}

/// The `source` object of `providers --json`: the checkout a provider is built from, what
/// its hello reports it runs (only with `--hello`), and whether its artifact is stale.
#[derive(Deserialize, Debug, Default)]
#[serde(default)]
pub struct Source {
    pub path: Option<String>,
    pub revision: Option<String>,
    pub dirty: Option<bool>,
    pub jj_working_copy: Option<String>,
    pub runs: Option<String>,
    pub runs_revision: Option<String>,
    pub stale: Option<bool>,
    pub stale_reason: Option<String>,
}

pub fn parse(text: &str) -> Result<Vec<Provider>, String> {
    #[derive(Deserialize)]
    struct Listing {
        providers: BTreeMap<String, Provider>,
    }
    let listing: Listing = serde_json::from_str(text).map_err(|error| error.to_string())?;
    Ok(listing
        .providers
        .into_iter()
        .map(|(id, mut provider)| {
            provider.id = id;
            provider
        })
        .collect())
}

/// Which onboarding levels are ready. Level 1 needs at least one kit provider, so an
/// empty kit does not count as ready.
#[derive(Debug, PartialEq)]
pub struct Ladder {
    pub conformance: bool,
    pub kit: bool,
    pub partners: usize,
    pub published: bool,
}

pub fn ladder(providers: &[Provider], published: &str) -> Ladder {
    let kit: Vec<&Provider> = providers.iter().filter(|provider| provider.kit).collect();
    Ladder {
        conformance: providers.iter().any(|provider| provider.id == REFERENCE && provider.installed),
        kit: !kit.is_empty() && kit.iter().all(|provider| provider.installed),
        partners: providers.iter().filter(|provider| provider.installed && !provider.kit).count(),
        published: !published.trim().is_empty(),
    }
}

pub fn ladder_strip(ui: &mut egui::Ui, ladder: &Ladder) {
    let ready = |met: bool| if met { "ready" } else { "not ready" };
    let levels = [
        ("Level 0", "Conformance", ready(ladder.conformance).to_owned()),
        ("Level 1", "Kit", ready(ladder.kit).to_owned()),
        ("Level 2", "Partners", format!("{} installed", ladder.partners)),
        ("Level 3", "Published", ready(ladder.published).to_owned()),
    ];
    ui.horizontal_wrapped(|ui| {
        for (level, name, state) in levels {
            egui::Frame::group(ui.style()).show(ui, |ui| {
                ui.strong(level);
                ui.label(name);
                ui.label(state);
            });
        }
    });
}

/// The table, and the id of the provider whose Source cell was clicked this frame.
pub fn provider_table(ui: &mut egui::Ui, providers: &[Provider]) -> Option<String> {
    let mut opened = None;
    // The scroll area handles windows narrower than the table.
    egui::ScrollArea::horizontal()
        .id_salt("v2-providers-scroll")
        .show(ui, |ui| provider_grid(ui, providers, &mut opened));
    opened
}

/// One narrow column per role keeps every cell on one line.
fn provider_grid(ui: &mut egui::Ui, providers: &[Provider], opened: &mut Option<String>) -> egui::Response {
    egui::Grid::new("v2-providers").striped(true).spacing([14.0, 6.0]).show(ui, |ui| {
        for header in ["Provider", "Kind", "Kit", "State", "Source"] {
            ui.strong(header);
        }
        for role in ROLES {
            ui.strong(role);
        }
        ui.end_row();
        for provider in providers {
            ui.vertical(|ui| {
                one_line(ui, RichText::new(provider.id.as_str()));
                one_line(ui, RichText::new(provider.name.as_str()).small().weak());
            });
            one_line(ui, RichText::new(provider.kind.as_str()));
            one_line(ui, RichText::new(if provider.kit { "kit" } else { "" }));
            ui.vertical(|ui| {
                ui.set_max_width(260.0);
                ui.label(match (provider.installed, &provider.reason) {
                    (true, _) => "installed".to_owned(),
                    (false, Some(reason)) => format!("not installed: {reason}"),
                    (false, None) => "not installed".to_owned(),
                });
            });
            source_cell(ui, provider, opened);
            for role in ROLES {
                let claimed = provider.roles.iter().any(|claimed| claimed == role);
                role_mark(ui, claimed)
                    .on_hover_text(if claimed { format!("claims {role}") } else { format!("does not claim {role}") });
            }
            ui.end_row();
        }
    }).response
}

/// The Source column: the checkout's path, what runs (or its short revision), and warnings.
/// Clicking any line opens the provider's delta panel. Hover and Copy both give the full source details.
fn source_cell(ui: &mut egui::Ui, provider: &Provider, opened: &mut Option<String>) {
    let source = &provider.source;
    let details = source_details(source);
    let warn = ui.visuals().warn_fg_color;
    let home = std::env::var("HOME").ok();
    let mut clicked = false;
    ui.vertical(|ui| {
        ui.set_max_width(260.0);
        let path = match &source.path {
            Some(path) => short_path(path, home.as_deref()),
            None => "no checkout".to_owned(),
        };
        clicked |= source_line(ui, RichText::new(path), &details).clicked();
        let runs = match (&source.runs, &source.revision) {
            (Some(runs), _) => Some(format!("runs {runs}")),
            (None, Some(revision)) => Some(revision.chars().take(8).collect()),
            (None, None) => None,
        };
        if let Some(runs) = runs {
            clicked |= source_line(ui, RichText::new(runs).small().weak(), &details).clicked();
        }
        if source.dirty == Some(true) {
            clicked |= source_line(ui, RichText::new("uncommitted changes").color(warn), &details).clicked();
        }
        if source.stale == Some(true) {
            clicked |= source_line(ui, RichText::new("stale: rebuild").color(warn), &details).clicked();
        }
    });
    if clicked {
        *opened = Some(provider.id.clone());
    }
}

/// One line of the Source cell: clickable, with the full details on hover and in its Copy menu.
fn source_line(ui: &mut egui::Ui, text: RichText, details: &str) -> egui::Response {
    let response = ui.add(egui::Label::new(text).sense(egui::Sense::click()));
    copy_menu(&response, details);
    response.on_hover_text(details).on_hover_cursor(egui::CursorIcon::PointingHand)
}

/// A path with the home directory written as `~`.
pub fn short_path(path: &str, home: Option<&str>) -> String {
    match home.filter(|home| !home.is_empty()) {
        Some(home) if path == home => "~".to_owned(),
        Some(home) => match path.strip_prefix(home).and_then(|rest| rest.strip_prefix('/')) {
            Some(rest) => format!("~/{rest}"),
            None => path.to_owned(),
        },
        None => path.to_owned(),
    }
}

/// Every known field of a source, one per line: the full text for hover and Copy.
pub fn source_details(source: &Source) -> String {
    let mut lines = Vec::new();
    if let Some(path) = &source.path {
        lines.push(format!("path: {path}"));
    }
    if let Some(revision) = &source.revision {
        lines.push(format!("revision: {revision}"));
    }
    if let Some(dirty) = source.dirty {
        lines.push(format!("uncommitted changes: {}", if dirty { "yes" } else { "no" }));
    }
    if let Some(working_copy) = &source.jj_working_copy {
        lines.push(format!("jj working copy: {working_copy}"));
    }
    if let Some(runs) = &source.runs {
        lines.push(format!("runs: {runs}"));
    }
    if let Some(runs_revision) = &source.runs_revision {
        lines.push(format!("runs revision: {runs_revision}"));
    }
    if let Some(reason) = &source.stale_reason {
        lines.push(reason.clone());
    }
    lines.join("\n")
}

/// A painted dot: filled for a claimed role, a faint small one otherwise. Painted rather
/// than a glyph because egui's default font has no filled-circle character.
fn role_mark(ui: &mut egui::Ui, claimed: bool) -> egui::Response {
    let size = egui::vec2(12.0, ui.text_style_height(&egui::TextStyle::Body));
    let (rect, response) = ui.allocate_exact_size(size, egui::Sense::hover());
    let visuals = ui.visuals();
    if claimed {
        ui.painter().circle_filled(rect.center(), 4.5, visuals.strong_text_color());
    } else {
        ui.painter().circle_filled(rect.center(), 1.5, visuals.weak_text_color());
    }
    response
}

/// A label that never wraps, so a narrow cell cannot stack its letters vertically.
fn one_line(ui: &mut egui::Ui, text: RichText) -> egui::Response {
    ui.add(egui::Label::new(text).wrap_mode(egui::TextWrapMode::Extend))
}

#[cfg(test)]
mod tests {
    use super::*;

    const LISTING: &str = include_str!("../tests/fixtures/providers-sample.json");

    fn provider(id: &str, kit: bool, installed: bool) -> Provider {
        Provider { id: id.into(), kit, installed, ..Default::default() }
    }

    #[test]
    fn listing_parses_in_id_order_with_reasons_and_roles() {
        let providers = parse(LISTING).unwrap();
        let ids: Vec<&str> = providers.iter().map(|provider| provider.id.as_str()).collect();
        assert_eq!(ids, ["bip375-reference", "btclib", "coldcard", "spdk"]);
        let coldcard = &providers[2];
        assert!(!coldcard.installed);
        assert_eq!(coldcard.reason.as_deref(), Some("checkout coldcard is not present"));
        assert_eq!(coldcard.roles, ["contribute", "resolve", "sign", "spend"]);
        assert!(providers[1].kit && providers[1].reason.is_none());
        assert_eq!(providers[3].kind, "library");
        assert_eq!(providers[1].source.dirty, Some(true));
        assert_eq!(providers[3].source.runs.as_deref(), Some("spdk@local:v0.3.1 rust-psbt@5f6e7d8c"));
        assert_eq!(providers[3].source.stale, Some(true));
        assert_eq!(providers[2].source.path, None);
    }

    #[test]
    fn source_without_hello_or_a_checkout_parses_to_unknowns() {
        let providers = parse(r#"{"providers": {"tool": {"name": "T", "kind": "validator", "installed": true,
            "source": {"path": null, "stale": null}}}}"#).unwrap();
        assert_eq!(providers[0].source.path, None);
        assert_eq!(providers[0].source.revision, None);
        assert_eq!(providers[0].source.runs, None);
        let bare = parse(r#"{"providers": {"tool": {"name": "T", "kind": "validator"}}}"#).unwrap();
        assert!(bare[0].source.path.is_none() && bare[0].source.stale.is_none());
    }

    #[test]
    fn home_is_written_as_tilde_only_at_a_path_boundary() {
        assert_eq!(short_path("/Users/macgyver/src/spdk", Some("/Users/macgyver")), "~/src/spdk");
        assert_eq!(short_path("/Users/macgyver", Some("/Users/macgyver")), "~");
        assert_eq!(short_path("/Users/macgyverx/src", Some("/Users/macgyver")), "/Users/macgyverx/src");
        assert_eq!(short_path("/opt/src", None), "/opt/src");
    }

    #[test]
    fn source_details_names_the_jj_working_copy_only_when_it_is_reported() {
        let source = Source { jj_working_copy: Some("f".repeat(40)), ..Default::default() };
        assert_eq!(source_details(&source), format!("jj working copy: {}", "f".repeat(40)));
        assert_eq!(source_details(&Source::default()), "");
    }

    #[test]
    fn source_details_lists_every_known_field_in_full() {
        let providers = parse(LISTING).unwrap();
        let details = source_details(&providers[3].source);
        assert_eq!(details.lines().count(), 6);
        assert!(details.contains("path: /Users/macgyver/src/spdk"));
        assert!(details.contains("revision: 9b7d3e21c4a80f56d1e2b3a4c5d6e7f8091a2b3c"));
        assert!(details.contains("runs revision: 9b7d3e21c4a80f56d1e2b3a4c5d6e7f8091a2b3c"));
        assert!(details.ends_with("rebuild it"));
        assert!(!source_details(&providers[2].source).contains("path"));
    }

    #[test]
    fn provider_table_fits_a_1280_px_window_without_scrolling() {
        let providers = parse(LISTING).unwrap();
        let context = egui::Context::default();
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(4000.0, 1100.0))),
            ..Default::default()
        };
        let mut right_edge = 0.0;
        let mut output = context.run_ui(input, |root_ui| {
            egui::CentralPanel::default().show(root_ui, |ui| {
                right_edge = provider_grid(ui, &providers, &mut None).rect.right();
            });
        });
        output.textures_delta.clear();
        assert!(right_edge <= 1280.0, "provider table is {right_edge} px wide");
    }

    #[test]
    fn listing_that_is_not_json_or_lacks_providers_is_an_error() {
        assert!(parse("not json").is_err());
        assert!(parse(r#"{"other": {}}"#).is_err());
    }

    #[test]
    fn ladder_counts_installed_partners_and_needs_every_kit_provider() {
        let providers = parse(LISTING).unwrap();
        assert_eq!(
            ladder(&providers, ""),
            Ladder { conformance: true, kit: true, partners: 1, published: false }
        );
        assert!(ladder(&providers, " reports/matrix.json ").published);
    }

    #[test]
    fn ladder_is_not_ready_without_the_reference_or_with_a_missing_kit_provider() {
        let providers = [provider("btclib", true, true), provider("bip375-reference", false, false)];
        assert_eq!(
            ladder(&providers, ""),
            Ladder { conformance: false, kit: true, partners: 0, published: false }
        );
        let missing_kit = [provider("btclib", true, false)];
        assert!(!ladder(&missing_kit, "").kit);
        assert!(!ladder(&[], "").kit);
    }
}
