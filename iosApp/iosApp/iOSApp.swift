import SwiftUI
import Shared
import UIKit
import UserNotifications

@main
struct iOSApp: App {

    @ObservedObject private var preferences: PreferencesViewModel
    @StateObject private var navigationManager = NavigationManager()

    init() {
        ArrmadaRenewalStatus.markBackgrounded(false)
        KoinHelperKt.doInitKoin()
        ArrmadaSeed.runIfNeeded()
        LoggingHelperKt.doInitLogging()
        NetworkUtilsKt.initializeNetworkUtils()
        IOSCrashManager.shared.initialize()
        preferences = PreferencesViewModel()
    }

    private var latestUpdate: FeatureUpdate {
        ReleaseNotes.shared.latestUpdate
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(navigationManager)
                .onAppear {
                    UNUserNotificationCenter.current().delegate = navigationManager
                }
                .onReceive(NotificationCenter.default.publisher(for: UIApplication.willEnterForegroundNotification)) { _ in
                    ArrmadaRenewalStatus.markBackgrounded(false)
                }
                .onReceive(NotificationCenter.default.publisher(for: UIApplication.didEnterBackgroundNotification)) { _ in
                    ArrmadaRenewalStatus.markBackgrounded(true)
                }
                .sheet(isPresented: Binding<Bool>(
                    get: { preferences.shouldShowReleaseNotes },
                    set: { _ in preferences.markReleaseNotesAsSeen() }
                )) {
                    ReleaseNotesSheet()
                }
        }
    }
}

extension View {
    func apply<V: View>(@ViewBuilder _ block: (Self) -> V) -> V { block(self) }

    @ViewBuilder
    func glassCompatibleButtonStyle() -> some View {
        if #available(iOS 26, *) {
            self.buttonStyle(.glassProminent)
        } else {
            self
        }
    }
}
