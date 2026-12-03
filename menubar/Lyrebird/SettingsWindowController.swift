import AppKit

@MainActor
final class SettingsWindowController: NSWindowController {
    private let model: AppModel
    let controlURL = NSTextField()
    let launcher = NSTextField()
    let profile = NSTextField()
    private let error = NSTextField(wrappingLabelWithString: "")

    init(model: AppModel) {
        self.model = model
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 500, height: 340), styleMask: [.titled, .closable],
            backing: .buffered, defer: false)
        super.init(window: window)
        window.title = "Lyrebird Settings"
        window.isReleasedWhenClosed = false

        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 10

        func field(_ title: String, _ input: NSTextField, _ placeholder: String) {
            let label = NSTextField(labelWithString: title)
            label.font = .systemFont(ofSize: 12, weight: .medium)
            stack.addArrangedSubview(label)
            input.placeholderString = placeholder
            input.setAccessibilityLabel(title)
            stack.addArrangedSubview(input)
            input.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }

        field("Control URL", controlURL, Config.defaultControlURL)
        field("lyrebird launcher path", launcher, "Path to the lyrebird executable")
        field("Profile directory", profile, "~/lyrebird-profiles/my-app")

        let note = NSTextField(
            wrappingLabelWithString:
                "The profile holds your hosts, scenarios and simulator bundle ID. Leave the profile blank to use the engine’s default. Leave the launcher blank to find it automatically."
        )
        note.font = .systemFont(ofSize: 12)
        note.textColor = .secondaryLabelColor
        stack.addArrangedSubview(note)
        note.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true

        error.textColor = .systemRed
        stack.addArrangedSubview(error)
        error.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true

        let cancel = NSButton(title: "Cancel", target: self, action: #selector(cancelClicked))
        cancel.keyEquivalent = "\u{1b}"
        let saveButton = NSButton(title: "Save", target: self, action: #selector(saveClicked))
        saveButton.keyEquivalent = "\r"
        let buttons = NSStackView(views: [NSView(), cancel, saveButton])
        stack.addArrangedSubview(buttons)
        buttons.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true

        stack.translatesAutoresizingMaskIntoConstraints = false
        let contentView = window.contentView!
        contentView.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: contentView.leadingAnchor, constant: 20),
            stack.trailingAnchor.constraint(equalTo: contentView.trailingAnchor, constant: -20),
            stack.topAnchor.constraint(equalTo: contentView.topAnchor, constant: 20),
            stack.bottomAnchor.constraint(equalTo: contentView.bottomAnchor, constant: -20),
        ])
        window.center()
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func showWindow(_ sender: Any?) {
        // Only reload persisted values when opening a hidden window so choosing Settings… while
        // the window is already visible never discards unsaved edits.
        if window?.isVisible != true {
            controlURL.stringValue = Config.defaults.string(forKey: Config.controlURLKey) ?? Config.defaultControlURL
            launcher.stringValue = Config.defaults.string(forKey: Config.lyrebirdPathKey) ?? ""
            profile.stringValue = Config.profilePath
            error.stringValue = ""
        }
        super.showWindow(sender)
        window?.makeKeyAndOrderFront(sender)
    }

    @objc private func cancelClicked() {
        close()
    }

    @objc private func saveClicked() {
        save()
    }

    func save() {
        let text = controlURL.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        do {
            _ = try Config.validateControlURL(text)
        } catch {
            self.error.stringValue = error.localizedDescription
            return
        }
        let launcher = self.launcher.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let profile = self.profile.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        if !profile.isEmpty, !profile.hasPrefix("/"), !profile.hasPrefix("~") {
            self.error.stringValue =
                "Profile directory must be an absolute path (starting with `/` or `~`), or left blank."
            return
        }
        Task {
            if let refusal = await model.commitSettings(controlURL: text, launcher: launcher, profile: profile) {
                self.error.stringValue = refusal
                return
            }
            close()
        }
    }
}
