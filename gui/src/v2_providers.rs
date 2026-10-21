//! The Providers screen: the registry from `sp_interop.cli providers --json`, the
//! onboarding ladder, and one row per provider with its role chips.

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

pub fn provider_table(ui: &mut egui::Ui, providers: &[Provider]) {
    // One narrow column per role keeps every cell on one line; the scroll area
    // handles windows narrower than the table.
    egui::ScrollArea::horizontal().id_salt("v2-providers-scroll").show(ui, |ui| {
        egui::Grid::new("v2-providers").striped(true).spacing([14.0, 6.0]).show(ui, |ui| {
            for header in ["Provider", "Kind", "Kit", "State"] {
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
                for role in ROLES {
                    let claimed = provider.roles.iter().any(|claimed| claimed == role);
                    role_mark(ui, claimed)
                        .on_hover_text(if claimed { format!("claims {role}") } else { format!("does not claim {role}") });
                }
                ui.end_row();
            }
        });
    });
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
